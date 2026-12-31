"""End-to-end HiSLIP tests against a bare-bones in-process server.

The server speaks the real wire protocol on both channels (HiSLIP 6.1 setup,
6.10 message size, 6.11 interrupted, 6.12 device clear). TCP is replaced by
socketpairs injected where ``Instrument`` opens its sockets, so no port is bound.
"""

import socket
import struct
import threading
import time
import types

import pytest

from pyvisa_py.protocols import hislip
from pyvisa_py.protocols.hislip import RxHeader, receive_exact, send_msg


class _PairEnd(socket.socket):
    """Client end of a socketpair that tolerates the TCP-only calls."""

    def connect(self, address):  # already connected
        return None

    def setsockopt(self, *args, **kwargs):
        try:
            super().setsockopt(*args, **kwargs)
        except OSError:
            pass  # TCP options do not apply to a local socketpair


class FakeHiSLIPServer:
    """Synchronized-mode server: answers ``b"Q?\\n"`` with ``b"ok"``."""

    SESSION_ID = 0x1234

    def __init__(self):
        self.sync = None
        self.async_ = None
        self.requests = []
        self._channels = []

    def socket_factory(self, *args, **kwargs):
        """First call is the synchronous channel, the second the async one."""
        client_side, server_side = socket.socketpair()
        server_side.settimeout(10)
        is_sync = not self._channels
        self._channels.append(server_side)
        if is_sync:
            self.sync = server_side
        else:
            self.async_ = server_side
        threading.Thread(
            target=self._serve, args=(server_side, is_sync), daemon=True
        ).start()
        return _PairEnd(fileno=client_side.detach())

    def _serve(self, sock, is_sync):
        try:
            while True:
                header = RxHeader(sock)
                payload = bytes(receive_exact(sock, header.payload_length))
                self.requests.append((header.msg_type, payload))
                (self._handle_sync if is_sync else self._handle_async)(header, payload)
        except (OSError, RuntimeError):
            pass  # client closed

    def _handle_sync(self, header, payload):
        if header.msg_type == "Initialize":
            send_msg(
                self.sync, "InitializeResponse", 0, (0x0100 << 16) | self.SESSION_ID
            )
        elif header.msg_type == "DeviceClearComplete":
            send_msg(self.sync, "DeviceClearAcknowledge", header.control_code, 0)
        elif header.msg_type == "DataEnd" and payload == b"Q?\n":
            send_msg(self.sync, "DataEnd", 0, header.message_parameter, b"ok")

    def _handle_async(self, header, payload):
        if header.msg_type == "AsyncInitialize":
            send_msg(self.async_, "AsyncInitializeResponse", 0, 0)
        elif header.msg_type == "AsyncMaxMsgSize":
            send_msg(
                self.async_, "AsyncMaxMsgSizeResponse", 0, 0, struct.pack("!Q", 1 << 20)
            )
        elif header.msg_type == "AsyncDeviceClear":
            send_msg(self.async_, "AsyncDeviceClearAcknowledge", 0, 0)

    def declare_interrupted(self, message_id=0xFFFF_FF00):
        """HiSLIP 6.11: AsyncInterrupted on the async channel, then Interrupted."""
        send_msg(self.async_, "AsyncInterrupted", 0, message_id)
        send_msg(self.sync, "Interrupted", 0, message_id)

    def close(self):
        for channel in self._channels:
            channel.close()


@pytest.fixture
def server_and_instrument(monkeypatch):
    server = FakeHiSLIPServer()
    fake_socket = types.SimpleNamespace(
        **{name: getattr(socket, name) for name in dir(socket)}
    )
    fake_socket.socket = server.socket_factory
    monkeypatch.setattr(hislip, "socket", fake_socket)
    instrument = hislip.Instrument("fake-host", timeout=1.0)
    try:
        yield server, instrument
    finally:
        instrument.close()
        server.close()


def _wait_for(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.005)


def test_query_round_trip(server_and_instrument):
    _, instrument = server_and_instrument
    instrument.send(b"Q?\n")
    assert instrument.receive(2) == b"ok"


def test_read_works_after_abort_raced_with_server_interrupted(server_and_instrument):
    """Ctrl-C style abort of a read while the server declares an interrupted error.

    The async worker records AsyncInterrupted; the abort recovery then drains
    the unread synchronous Interrupted. The device clear that follows clears
    both, so the next query must be answered normally instead of being
    discarded while waiting for an Interrupted that will never arrive.
    """
    server, instrument = server_and_instrument

    outcome = []

    def read():
        try:
            instrument.receive(10)
        except hislip.HiSLIPInterruptedError as exc:
            outcome.append(exc)

    reader = threading.Thread(target=read)
    reader.start()
    _wait_for(instrument._receiving.is_set)
    instrument.terminate()
    reader.join(timeout=2)
    assert outcome  # the read was aborted locally

    # The server's interrupted error crosses the local abort.
    server.declare_interrupted()
    _wait_for(lambda: instrument._async_interrupted_seen)

    instrument.complete_terminate()

    instrument.send(b"Q?\n")
    assert instrument.receive(2) == b"ok"
