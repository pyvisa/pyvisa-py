"""HiSLIP response MessageID validation over real sockets."""

import socket
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from pyvisa import constants
from pyvisa_py.protocols import hislip
from pyvisa_py.protocols.hislip import (
    HEADER_FORMAT,
    HEADER_SIZE,
    MESSAGETYPE,
    CancellableSocket,
    Instrument,
    RxHeader,
    receive_exact,
    send_msg,
)
from pyvisa_py.tcpip import TCPIPInstrHiSLIP


@pytest.fixture
def link():
    server, raw = socket.socketpair()
    client = CancellableSocket(raw)
    client.settimeout(0.2)
    instrument = object.__new__(Instrument)
    instrument._sync = client
    instrument._receiving = threading.Event()
    instrument._receive_state_lock = threading.Lock()
    instrument._transaction_lock = threading.Condition()
    instrument._rmt_in_flight = False
    instrument._sync_send_lock = threading.Lock()
    instrument.last_message_id = 0x1234
    instrument._message_id = 0x1236
    instrument._max_msg_size = 1024
    instrument._msg_type = ""
    instrument._payload_remaining = 0
    instrument._rmt = 0
    instrument._last_read_rmt = False
    instrument._last_read_termchar = False
    try:
        yield instrument, server
    finally:
        client.close()
        server.close()


@pytest.fixture
def session(link):
    instrument, _ = link
    session = object.__new__(TCPIPInstrHiSLIP)
    session.interface = instrument
    session.attrs = {
        constants.ResourceAttribute.suppress_end_enabled: False,
        constants.ResourceAttribute.termchar_enabled: False,
        constants.ResourceAttribute.termchar: ord("\n"),
    }
    return session


@pytest.mark.parametrize("payload", [b"stale", b""])
def test_wildcard_dataend_is_discarded(link, session, payload):
    instrument, server = link
    send_msg(server, "DataEnd", 0, 0xFFFF_FFFF, payload)
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"fresh")

    assert session.read(100) == (b"fresh", constants.StatusCode.success)


@pytest.mark.parametrize("kind", ["Data", "DataEnd"])
@pytest.mark.parametrize("payload", [b"wrong", b""])
def test_mismatched_id_discards_buffered_prefix(link, session, kind, payload):
    instrument, server = link
    send_msg(server, "Data", 0, instrument.last_message_id, b"prefix-")
    send_msg(server, kind, 0, 0x2222, payload)
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"fresh")

    assert session.read(100) == (b"fresh", constants.StatusCode.success)


@pytest.mark.parametrize(
    "kind, message_id", [("DataEnd", 0xFFFF_FFFF), ("Data", 0x2222)]
)
def test_discard_resumes_after_timeout(link, session, kind, message_id):
    instrument, server = link
    send_msg(server, "Data", 0, instrument.last_message_id, b"old prefix")
    server.sendall(
        struct.pack(HEADER_FORMAT, b"HS", MESSAGETYPE[kind], 0, message_id, 4)
    )

    assert session.read(100) == (b"", constants.StatusCode.error_timeout)
    server.sendall(b"ab")
    assert session.read(100) == (b"", constants.StatusCode.error_timeout)

    server.sendall(b"cd")
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"fresh")
    assert session.read(100) == (b"fresh", constants.StatusCode.success)


@pytest.mark.parametrize("kind", ["Data", "DataEnd", "Trigger"])
def test_failed_send_preserves_partial_response(link, session, kind):
    instrument, server = link
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"abcd")
    assert session.read(2) == (b"ab", constants.StatusCode.success_max_count_read)

    instrument._sync.shutdown(socket.SHUT_WR)  # Reads still work; sends cannot.
    with pytest.raises(OSError):
        if kind == "Trigger":
            instrument.trigger()
        else:
            instrument.send(b"?", send_end=kind == "DataEnd")

    assert session.read(10) == (b"cd", constants.StatusCode.success)


def test_trigger_does_not_wait_for_pending_response_tail(link, session):
    instrument, server = link
    server.settimeout(1)
    server.sendall(
        struct.pack(
            HEADER_FORMAT,
            b"HS",
            MESSAGETYPE["DataEnd"],
            0,
            instrument.last_message_id,
            4,
        )
        + b"ab"
    )
    assert session.read(2) == (b"ab", constants.StatusCode.success_max_count_read)

    instrument.trigger()
    header = RxHeader(server)
    assert header.msg_type == "Trigger"
    server.sendall(b"cd")
    send_msg(server, "DataEnd", 0, header.message_parameter, b"fresh")
    assert session.read(10) == (b"fresh", constants.StatusCode.success)


@pytest.mark.parametrize(
    "old_kind, tail, send_kind, timeout",
    [
        ("DataEnd", b"cd", "Trigger", False),
        ("Data", b"", "DataEnd", False),
        ("DataEnd", b"cd", "Data", True),
    ],
)
def test_send_invalidates_active_read(
    link, session, monkeypatch, old_kind, tail, send_kind, timeout
):
    instrument, server = link
    server.settimeout(2)
    instrument._sync.settimeout(0.5 if timeout else 2)
    waiting = threading.Event()
    saw_prefix = False
    recv_into = instrument._sync.recv_into

    def observe_read(buffer, nbytes=0, flags=0):
        nonlocal saw_prefix
        if saw_prefix:
            waiting.set()
        n = recv_into(buffer, nbytes, flags)
        if bytes(buffer[:n]) == b"ab":
            saw_prefix = True
        return n

    monkeypatch.setattr(instrument._sync, "recv_into", observe_read)
    server.sendall(
        struct.pack(
            HEADER_FORMAT,
            b"HS",
            MESSAGETYPE[old_kind],
            0,
            instrument.last_message_id,
            2 + len(tail),
        )
        + b"ab"
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        read = pool.submit(session.read, 4)
        assert waiting.wait(1)
        if send_kind == "Trigger":
            instrument.trigger()
        else:
            instrument.send(b"?", send_end=send_kind == "DataEnd")
        header = RxHeader(server)
        assert header.msg_type == send_kind
        if header.payload_length:
            assert server.recv(1) == b"?"
        if timeout:
            assert read.result(timeout=2) == (b"", constants.StatusCode.error_timeout)
        server.sendall(tail)
        send_msg(server, "DataEnd", 0, header.message_parameter, b"NEW!")
        result = session.read(4) if timeout else read.result(timeout=2)
        assert result == (b"NEW!", constants.StatusCode.success)


def test_wildcard_data_is_valid(link, session):
    instrument, server = link
    send_msg(server, "Data", 0, 0xFFFF_FFFF, b"prefix-")
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"fresh")

    assert session.read(100) == (b"prefix-fresh", constants.StatusCode.success)


@contextmanager
def hold_sync_payload(monkeypatch, sock, *, fail=False):
    """Hold a real frame's payload outside the transaction lock."""
    header_remaining = HEADER_SIZE
    release_payload = threading.Event()
    send_nowait = sock.send_nowait
    wait_writable = sock._wait_writable

    def send(data, flags=0):
        nonlocal header_remaining
        if header_remaining:
            sent = send_nowait(data[:header_remaining], flags)
            header_remaining -= sent
            return sent
        if fail:
            raise OSError("test write failure after the header")
        return send_nowait(data, flags)

    def wait(timeout):
        if not header_remaining:
            assert release_payload.wait(3), "test did not release the sync payload"
        wait_writable(timeout)

    with monkeypatch.context() as scoped:
        scoped.setattr(sock, "send_nowait", send)
        scoped.setattr(sock, "_wait_writable", wait)
        try:
            yield release_payload
        finally:
            release_payload.set()


def test_read_drains_response_while_write_is_backpressured(link, session, monkeypatch):
    instrument, server = link
    size = 256 * 1024
    command, response = b"W" * size, b"R" * size
    instrument._max_msg_size = 2 * size
    for sock in (instrument._sync, server):
        sock.settimeout(2)

    previous_id = instrument.last_message_id
    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        hold_sync_payload(monkeypatch, instrument._sync) as release_payload,
    ):
        write = pool.submit(instrument.send, command)
        header = RxHeader(server)
        assert header.payload_length == size
        read = pool.submit(session.read, size)
        send_msg(server, "DataEnd", 0, previous_id, response)
        assert not write.done()
        assert instrument.last_message_id == previous_id
        assert read.result(timeout=3) == (response, constants.StatusCode.success)
        release_payload.set()
        assert receive_exact(server, size) == command
        assert write.result(timeout=3) == size

    instrument.trigger()
    _, msg_type, rmt, _, _ = struct.unpack(
        HEADER_FORMAT, receive_exact(server, HEADER_SIZE)
    )
    assert (msg_type, rmt) == (MESSAGETYPE["Trigger"], 1)


@pytest.mark.parametrize("wildcard", [False, True])
def test_reply_before_send_returns(link, session, monkeypatch, wildcard):
    instrument, server = link
    server.settimeout(2)
    instrument._sync.settimeout(2)
    release_sender = threading.Event()

    def delay_send_return(*args, **kwargs):
        send_msg(*args, **kwargs)
        assert release_sender.wait(3)

    monkeypatch.setattr(hislip, "send_msg", delay_send_return)
    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(instrument.trigger)
        try:
            header = RxHeader(server)
            if wildcard:
                send_msg(server, "Data", 0, 0xFFFF_FFFF, b"prefix-")
            send_msg(server, "DataEnd", 0, header.message_parameter, b"reply")
            read = pool.submit(session.read, 20)
            expected = b"prefix-reply" if wildcard else b"reply"
            assert read.result(timeout=1) == (expected, constants.StatusCode.success)
        finally:
            release_sender.set()
        write.result(timeout=2)


@pytest.mark.parametrize("cancel", [True, False])
def test_early_reply_payload_wait_remains_interruptible(link, monkeypatch, cancel):
    instrument, server = link
    server.settimeout(2)
    instrument._sync.settimeout(None if cancel else 0.1)
    release = threading.Event()
    received_header = threading.Event()
    recv_into = instrument._sync.recv_into

    def delay_send_return(*args, **kwargs):
        send_msg(*args, **kwargs)
        assert release.wait(3)

    def observe_header(buffer, nbytes=0, flags=0):
        n = recv_into(buffer, nbytes, flags)
        received_header.set()
        return n

    monkeypatch.setattr(hislip, "send_msg", delay_send_return)
    monkeypatch.setattr(instrument._sync, "recv_into", observe_header)
    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(instrument.trigger)
        try:
            msg_id = RxHeader(server).message_parameter
            server.sendall(
                struct.pack(HEADER_FORMAT, b"HS", MESSAGETYPE["DataEnd"], 0, msg_id, 4)
            )
            read = pool.submit(instrument.receive, 10)
            assert received_header.wait(1)
            if cancel:
                instrument.terminate()
            # Future.result's own TimeoutError must not satisfy the assertion.
            assert isinstance(
                read.exception(timeout=1),
                hislip.HiSLIPInterruptedError if cancel else socket.timeout,
            )
        finally:
            release.set()
        write.result(timeout=1)
    if not cancel:
        server.sendall(b"tail")
        assert instrument.receive(10) == b"tail"


def test_failed_send_does_not_claim_rmt_from_concurrent_status(link, monkeypatch):
    instrument, server = link
    server.settimeout(2)
    async_peer, async_client = socket.socketpair()
    async_peer.settimeout(2)
    instrument._async = hislip._ChannelSocket(async_client)
    instrument._async_channel = hislip.AsyncChannel(instrument._async)
    instrument._status_query_lock = threading.Lock()
    attempted, release = threading.Event(), threading.Event()

    def delay_trigger(sock, kind, *args, **kwargs):
        if kind == "Trigger":
            attempted.set()
            assert release.wait(3)
        return send_msg(sock, kind, *args, **kwargs)

    monkeypatch.setattr(hislip, "send_msg", delay_trigger)
    try:
        send_msg(server, "DataEnd", 0, instrument.last_message_id, b"read")
        assert instrument.receive() == b"read"
        instrument._sync.shutdown(socket.SHUT_WR)
        with ThreadPoolExecutor(max_workers=2) as pool:
            write = pool.submit(instrument.trigger)
            try:
                assert attempted.wait(1)
                status = pool.submit(instrument.async_status_query)
                first = RxHeader(async_peer)
                send_msg(async_peer, "AsyncStatusResponse", 0x10, 0)
                assert status.result(timeout=1) == 0x10
            finally:
                release.set()
            with pytest.raises(OSError):
                write.result(timeout=1)
            status = pool.submit(instrument.async_status_query)
            second = RxHeader(async_peer)
            send_msg(async_peer, "AsyncStatusResponse", 0, 0)
            assert status.result(timeout=1) == 0
        assert (first.control_code, second.control_code) == (1, 0)
        assert (
            first.message_parameter
            == second.message_parameter
            == instrument.last_message_id
        )
    finally:
        instrument._async_channel.close()
        async_client.close()
        async_peer.close()


@pytest.mark.parametrize("fail", [False, True])
def test_status_during_partial_rmt_frame(link, monkeypatch, fail):
    instrument, peer = link
    size = 256 * 1024
    instrument._max_msg_size = 2 * size
    instrument._sync.settimeout(2)
    peer.settimeout(2)
    status_peer, raw = socket.socketpair()
    status_peer.settimeout(2)
    raw.settimeout(2)
    instrument._async = hislip._ChannelSocket(raw)
    instrument._async_channel = hislip.AsyncChannel(instrument._async)
    instrument._status_query_lock = threading.Lock()
    waiting = threading.Event()
    wait_for_rmt = instrument._wait_for_rmt

    def observe_wait(deadline):
        waiting.set()
        wait_for_rmt(deadline)

    monkeypatch.setattr(instrument, "_wait_for_rmt", observe_wait)
    try:
        old_id = instrument.last_message_id
        send_msg(peer, "DataEnd", 0, old_id, b"old")
        assert instrument.receive() == b"old"
        with (
            ThreadPoolExecutor(max_workers=3) as pool,
            hold_sync_payload(
                monkeypatch, instrument._sync, fail=fail
            ) as release_payload,
        ):
            write = pool.submit(instrument.send, b"W" * size)
            _, kind, rmt, message_id, length = struct.unpack(
                HEADER_FORMAT, receive_exact(peer, HEADER_SIZE)
            )
            assert (kind, rmt, length) == (MESSAGETYPE["DataEnd"], 1, size)
            status = pool.submit(instrument.async_status_query)
            assert waiting.wait(1)
            # The unresolved RMT must not block unrelated async transactions.
            info = pool.submit(instrument.async_lock_info)
            assert RxHeader(status_peer).msg_type == "AsyncLockInfo"
            send_msg(status_peer, "AsyncLockInfoResponse", 0, 0)
            assert info.result(timeout=1) == 0
            assert not write.done()
            release_payload.set()
            if fail:
                with pytest.raises(
                    OSError, match="test write failure after the header"
                ):
                    write.result(timeout=3)
            else:
                assert receive_exact(peer, size) == b"W" * size
                assert write.result(timeout=3) == size
            query = RxHeader(status_peer)
            assert (query.control_code, query.message_parameter) == (
                (1, old_id) if fail else (0, message_id)
            )
            send_msg(status_peer, "AsyncStatusResponse", 0, 0)
            assert status.result(timeout=2) == 0
    finally:
        instrument._async_channel.close()
        status_peer.close()


def test_stale_messages_do_not_consume_requested_count(link, session):
    instrument, server = link
    send_msg(server, "Data", 0, instrument.last_message_id, b"old")
    send_msg(server, "Data", 0, 0x2222, b"wrong")
    send_msg(server, "DataEnd", 0, 0xFFFF_FFFF, b"also-wrong")
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"abcdef")

    assert session.read(4) == (b"abcd", constants.StatusCode.success_max_count_read)
    assert not instrument._last_read_rmt
    assert session.read(4) == (b"ef", constants.StatusCode.success)


def test_stale_message_terminators_are_not_delivered(link, session):
    instrument, server = link
    session.attrs[constants.ResourceAttribute.termchar_enabled] = True
    send_msg(server, "Data", 0, instrument.last_message_id, b"old")
    send_msg(server, "DataEnd", 0, 0x2222, b"wrong\n")
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"fresh\nrest")

    assert session.read(100) == (
        b"fresh\n",
        constants.StatusCode.success_termination_character_read,
    )
    assert not instrument._last_read_rmt
    assert session.read(100) == (b"rest", constants.StatusCode.success)


def test_discarded_end_does_not_override_count_status(link, session):
    instrument, server = link
    session.attrs[constants.ResourceAttribute.suppress_end_enabled] = True
    send_msg(server, "DataEnd", 0, instrument.last_message_id, b"old")
    send_msg(server, "Data", 0, 0x2222, b"wrong")
    send_msg(server, "Data", 0, instrument.last_message_id, b"fresh")

    assert session.read(5) == (b"fresh", constants.StatusCode.success_max_count_read)
    assert not instrument._last_read_rmt
    assert instrument._rmt == 0


def test_discard_preserves_previously_delivered_rmt(link, session):
    instrument, server = link
    instrument._rmt = 1
    send_msg(server, "DataEnd", 0, 0x2222, b"wrong")
    send_msg(server, "Data", 0, instrument.last_message_id, b"fresh")

    assert session.read(5) == (b"fresh", constants.StatusCode.success_max_count_read)
    assert not instrument._last_read_rmt
    assert instrument._rmt == 1
