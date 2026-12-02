"""Tests for HiSLIP device-clear synchronization and feature negotiation."""

import socket
import struct
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pyvisa import constants
from pyvisa_py.protocols.hislip import (
    HEADER_FORMAT,
    MESSAGETYPE,
    CancellableSocket,
    Instrument,
    RxHeader,
    send_msg,
)
from pyvisa_py.tcpip import TCPIPInstrHiSLIP


def test_device_clear_discards_pending_messages_and_uses_final_features():
    server, client = socket.socketpair()
    server.settimeout(1)
    client.settimeout(1)
    try:
        send_msg(server, "DataEnd", 0, 0xFFFF_FEFE, b"stale response")
        received_messages = []

        def acknowledge_device_clear():
            received_messages.append(RxHeader(server))
            send_msg(server, "DeviceClearAcknowledge", 1, 0, b"")

        server_thread = threading.Thread(target=acknowledge_device_clear)
        server_thread.start()

        instrument = object.__new__(Instrument)

        instrument._rx_partial = bytearray()
        instrument._sync = client
        instrument._async_channel = MagicMock()
        instrument._message_id = 0xFFFF_FF00
        instrument._feature_bitmap = 0
        instrument._rmt = 0
        instrument._payload_remaining = 0
        instrument._msg_type = ""
        instrument._last_read_rmt = False
        instrument._last_read_termchar = False
        instrument.async_device_clear = MagicMock(return_value=0x03)

        instrument.device_clear()
        server_thread.join(timeout=1)

        assert instrument.feature_bitmap == 0x01
        instrument.async_device_clear.assert_called_once_with()
        assert not server_thread.is_alive()
        assert len(received_messages) == 1
        sent_message = received_messages[0]
        assert sent_message.msg_type == "DeviceClearComplete"
        assert sent_message.control_code == 0x03
        assert sent_message.message_parameter == 0
        assert sent_message.payload_length == 0
        assert instrument._message_id == 0xFFFF_FF00
        assert instrument.last_message_id is None
    finally:
        server.close()
        client.close()


def test_device_clear_discards_partially_read_message():
    server, client = socket.socketpair()
    server.settimeout(1)
    client.settimeout(1)
    try:
        send_msg(server, "DataEnd", 0, 0xFFFF_FFFF, b"partial-and-remaining-payload")
        received_messages = []

        def acknowledge_device_clear():
            received_messages.append(RxHeader(server))
            send_msg(server, "DeviceClearAcknowledge", 0, 0, b"")

        server_thread = threading.Thread(target=acknowledge_device_clear)
        server_thread.start()

        instrument = object.__new__(Instrument)

        instrument._rx_partial = bytearray()
        instrument._sync = CancellableSocket(client)
        instrument._async_channel = MagicMock()
        instrument._message_id = 0xFFFF_FF00
        instrument._last_message_id = 0xFFFF_FF00
        instrument._feature_bitmap = 0
        instrument._rmt = 0
        instrument._payload_remaining = 0
        instrument._msg_type = ""
        instrument._last_read_rmt = False
        instrument._last_read_termchar = False
        instrument._receiving = threading.Event()
        instrument._receive_state_lock = threading.Lock()
        instrument.async_device_clear = MagicMock(return_value=0)

        assert instrument.receive(7) == b"partial"
        assert instrument._payload_remaining > 0

        instrument.device_clear()
        server_thread.join(timeout=1)

        assert not server_thread.is_alive()
        assert len(received_messages) == 1
        assert received_messages[0].msg_type == "DeviceClearComplete"
        assert instrument._payload_remaining == 0
        assert instrument._msg_type == ""
        assert instrument.last_message_id is None
    finally:
        server.close()
        instrument._sync.close()
        client.close()


def test_send_discards_partially_read_message():
    server, client = socket.socketpair()
    server.settimeout(1)
    client.settimeout(1)
    try:
        send_msg(server, "DataEnd", 0, 0xFFFF_FFFF, b"partial-and-remaining-payload")

        instrument = object.__new__(Instrument)

        instrument._rx_partial = bytearray()
        instrument._sync = CancellableSocket(client)
        instrument._max_msg_size = 4096
        instrument._message_id = 0xFFFF_FF00
        instrument._last_message_id = 0xFFFF_FF00
        instrument._rmt = 0
        instrument._payload_remaining = 0
        instrument._msg_type = ""
        instrument._last_read_rmt = False
        instrument._last_read_termchar = False
        instrument._receiving = threading.Event()
        instrument._receive_state_lock = threading.Lock()

        assert instrument.receive(7) == b"partial"
        assert instrument._payload_remaining > 0

        instrument.send(b"*IDN?\n")
        sent_header = RxHeader(server)
        assert sent_header.msg_type == "DataEnd"
        assert server.recv(sent_header.payload_length) == b"*IDN?\n"

        send_msg(server, "DataEnd", 0, sent_header.message_parameter, b"fresh\n")
        assert instrument.receive(4096) == b"fresh\n"
    finally:
        server.close()
        instrument._sync.close()
        client.close()


def test_device_clear_does_not_discard_fatal_error():
    server, client = socket.socketpair()
    server.settimeout(1)
    client.settimeout(1)
    try:
        send_msg(server, "FatalError", 0, 0, b"device failed")

        instrument = object.__new__(Instrument)

        instrument._rx_partial = bytearray()
        instrument._payload_remaining = 0
        instrument._sync = client

        with pytest.raises(RuntimeError, match="HiSLIP fatal error"):
            instrument.device_clear_complete(0)

        server.settimeout(0.05)
        with pytest.raises(socket.timeout):
            server.recv(1)
    finally:
        server.close()
        client.close()


@pytest.mark.parametrize(
    ("feature_bitmap", "expected_overlap"),
    [
        (0, constants.VI_FALSE),
        (0x01, constants.VI_TRUE),
    ],
)
def test_session_uses_final_overlap_feature(feature_bitmap, expected_overlap):
    session = object.__new__(TCPIPInstrHiSLIP)
    session.interface = MagicMock(feature_bitmap=feature_bitmap)
    session.attrs = {}

    session._update_feature_attributes()

    assert (
        session.attrs[constants.ResourceAttribute.tcpip_hislip_overlap_enable]
        == expected_overlap
    )


def test_resync_after_interrupted_read_consumes_whole_messages():
    """The resync must stay on message boundaries while the server streams.

    The sync stream is part-way through a header when the read was abandoned,
    and the server keeps sending whole Data messages before Interrupted.
    """
    server, client = socket.socketpair()
    server.settimeout(1)
    client.settimeout(1)
    instrument = object.__new__(Instrument)
    try:
        header = struct.pack(
            HEADER_FORMAT, b"HS", MESSAGETYPE["Data"], 0, 0xFFFF_FF00, 8
        )
        interrupted = struct.pack(
            HEADER_FORMAT, b"HS", MESSAGETYPE["Interrupted"], 0, 0xFFFF_FF00, 0
        )
        instrument._rx_partial = bytearray(header[:5])
        server.sendall(header[5:] + b"12345678")
        for _ in range(3):
            send_msg(server, "Data", 0, 0xFFFF_FF00, b"abcdefgh")
        server.sendall(interrupted)

        received_messages = []

        def acknowledge_device_clear():
            received_messages.append(RxHeader(server))
            send_msg(server, "DeviceClearAcknowledge", 0, 0, b"")

        server_thread = threading.Thread(target=acknowledge_device_clear)
        server_thread.start()

        instrument._sync = CancellableSocket(client)
        instrument._async_channel = MagicMock()
        instrument._message_id = 0xFFFF_FF02
        instrument._last_message_id = 0xFFFF_FF00
        instrument._feature_bitmap = 0
        instrument._rmt = 0
        instrument._payload_remaining = 0
        instrument._msg_type = ""
        instrument._last_read_rmt = False
        instrument._last_read_termchar = False
        instrument._needs_resync = True
        instrument._async_channel.wait.return_value = SimpleNamespace(control_code=0)

        instrument._response_outstanding = True
        instrument._stale_interrupt_expected = True

        assert instrument.resync_if_needed() is True
        server_thread.join(timeout=1)

        assert not server_thread.is_alive()
        assert [m.msg_type for m in received_messages] == ["DeviceClearComplete"]
        assert instrument._response_outstanding is False
        assert instrument._stale_interrupt_expected is False
        assert instrument._needs_resync is False
        assert instrument._message_id == 0xFFFF_FF00
        assert instrument.last_message_id is None
        assert len(instrument._rx_partial) == 0
    finally:
        instrument._sync.close()
        server.close()


def _make_resync_instrument(client, server_messages):
    """Instrument with a real sync socket and a mocked async channel."""
    instrument = object.__new__(Instrument)
    instrument._rx_partial = bytearray()
    instrument._sync = CancellableSocket(client)
    instrument._async_channel = MagicMock()
    instrument._async_channel.wait.return_value = SimpleNamespace(control_code=0)
    instrument._message_id = 0xFFFF_FF02
    instrument._last_message_id = 0xFFFF_FF00
    instrument._feature_bitmap = 0
    instrument._rmt = 0
    instrument._payload_remaining = 0
    instrument._msg_type = ""
    instrument._last_read_rmt = False
    instrument._last_read_termchar = False
    instrument._needs_resync = True
    return instrument


def _serve_device_clear(server, received):
    """Server side: send Interrupted, then acknowledge DeviceClearComplete."""
    send_msg(server, "Interrupted", 0, 0xFFFF_FF00)
    while True:
        try:
            header = RxHeader(server)
        except (OSError, RuntimeError):
            return
        received.append(header.msg_type)
        if header.msg_type == "DeviceClearComplete":
            send_msg(server, "DeviceClearAcknowledge", 0, 0)
            return


def test_interrupted_resync_resumes_without_resending_async_device_clear():
    """A second Ctrl-C during the clear must not wedge the session."""
    server, client = socket.socketpair()
    server.settimeout(2)
    client.settimeout(2)
    received = []
    instrument = _make_resync_instrument(client, [])
    try:
        # First attempt: Ctrl-C while waiting for AsyncDeviceClearAcknowledge.
        instrument._async_channel.wait.side_effect = [
            KeyboardInterrupt,
            SimpleNamespace(control_code=0),
        ]
        with pytest.raises(KeyboardInterrupt):
            instrument.resync_if_needed()
        assert instrument._needs_resync is True
        assert instrument._resync_stage == 1
        # The wait must leave the request pending for the retry.
        _, kwargs = instrument._async_channel.wait.call_args
        assert kwargs == {"abandon_on_interrupt": False}

        thread = threading.Thread(target=_serve_device_clear, args=(server, received))
        thread.start()
        assert instrument.resync_if_needed() is True
        thread.join(timeout=2)

        # AsyncDeviceClear was submitted once only; the retry just waited again.
        assert instrument._async_channel.submit.call_count == 1
        assert received == ["DeviceClearComplete"]
        assert instrument._needs_resync is False
        assert instrument._resync_stage == 0
        assert instrument.last_message_id is None
    finally:
        instrument._sync.close()
        server.close()


def test_interrupted_after_device_clear_complete_does_not_resend_it():
    server, client = socket.socketpair()
    server.settimeout(2)
    client.settimeout(2)
    received = []
    instrument = _make_resync_instrument(client, [])
    try:
        thread = threading.Thread(target=_serve_device_clear, args=(server, received))
        thread.start()

        real_wait_for_ack = instrument._receive_device_clear_ack
        calls = []

        def interrupted_once(wait):
            calls.append(wait)
            if wait and len(calls) == 2:
                raise KeyboardInterrupt
            return real_wait_for_ack(wait)

        instrument._receive_device_clear_ack = interrupted_once
        with pytest.raises(KeyboardInterrupt):
            instrument.resync_if_needed()
        assert instrument._resync_stage == 3
        assert instrument._needs_resync is True

        assert instrument.resync_if_needed() is True
        thread.join(timeout=2)

        assert received == ["DeviceClearComplete"]  # sent exactly once
        assert instrument._needs_resync is False
        assert instrument._resync_stage == 0
    finally:
        instrument._sync.close()
        server.close()


def test_failed_resync_starts_over_next_time():
    """A non-interrupt failure must not leave stale progress behind."""
    server, client = socket.socketpair()
    client.settimeout(2)
    instrument = _make_resync_instrument(client, [])
    try:
        instrument._async_channel.wait.side_effect = socket.timeout("timed out")
        with pytest.raises(socket.timeout):
            instrument.resync_if_needed()

        assert instrument._resync_stage == 0
        assert instrument._resync_pending is None
        assert instrument._needs_resync is True  # still has to be retried
    finally:
        instrument._sync.close()
        server.close()
