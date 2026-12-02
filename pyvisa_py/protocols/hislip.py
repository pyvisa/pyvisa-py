"""
Python implementation of HiSLIP protocol.  Based on the HiSLIP spec:

http://www.ivifoundation.org/downloads/Class%20Specifications/IVI-6.1_HiSLIP-1.1-2024-02-24.pdf
"""

import math
import queue
import select
import socket
import struct
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional, Sequence, Tuple

from pyvisa_py.common import LOGGER, BytesBuffer, MutableBytesBuffer, connect_timeout

PORT = 4880

MESSAGETYPE_STR: Dict[int, str] = {
    0: "Initialize",
    1: "InitializeResponse",
    2: "FatalError",
    3: "Error",
    4: "AsyncLock",
    5: "AsyncLockResponse",
    6: "Data",
    7: "DataEnd",
    8: "DeviceClearComplete",
    9: "DeviceClearAcknowledge",
    10: "AsyncRemoteLocalControl",
    11: "AsyncRemoteLocalResponse",
    12: "Trigger",
    13: "Interrupted",
    14: "AsyncInterrupted",
    15: "AsyncMaxMsgSize",
    16: "AsyncMaxMsgSizeResponse",
    17: "AsyncInitialize",
    18: "AsyncInitializeResponse",
    19: "AsyncDeviceClear",
    20: "AsyncServiceRequest",
    21: "AsyncStatusQuery",
    22: "AsyncStatusResponse",
    23: "AsyncDeviceClearAcknowledge",
    24: "AsyncLockInfo",
    25: "AsyncLockInfoResponse",
    26: "GetDescriptors",
    27: "GetDescriptorsResponse",
    28: "StartTLS",
    29: "AsyncStartTLS",
    30: "AsyncStartTLSResponse",
    31: "EndTLS",
    32: "AsyncEndTLS",
    33: "AsyncEndTLSResponse",
    34: "GetSaslMechanismList",
    35: "GetSaslMechanismListResponse",
    36: "AuthenticationStart",
    37: "AuthenticationExchange",
    38: "AuthenticationResult",
    # reserved for future use         39-127 inclusive
    # VendorSpecific                  128-255 inclusive
}
MESSAGETYPE: Dict[str, int] = {value: key for (key, value) in MESSAGETYPE_STR.items()}

FATALERRORMESSAGE: Dict[int, str] = {
    0: "Unidentified error",
    1: "Poorly formed message header",
    2: "Attempt to use connection without both channels established",
    3: "Invalid Initialization sequence",
    4: "Server refused connection due to maximum number of clients exceeded",
    5: "Secure connection failed",
    # 6-127:   reserved for HiSLIP extensions
    # 128-255: device defined errors
}
FATALERRORCODE: Dict[str, int] = {
    value: key for (key, value) in FATALERRORMESSAGE.items()
}

ERRORMESSAGE: Dict[int, str] = {
    0: "Unidentified error",
    1: "Unrecognized Message Type",
    2: "Unrecognized control code",
    3: "Unrecognized Vendor Defined Message",
    4: "Message too large",
    5: "Authentication failed",
    # 6-127:   Reserved
    # 128-255: Device defined errors
}
ERRORCODE: Dict[str, int] = {value: key for (key, value) in ERRORMESSAGE.items()}

# VISA access keys are at most 256 bytes including the terminating NUL; HiSLIP
# lock strings are kept within the same limit.
MAX_LOCK_STRING_LENGTH = 255

LOCKCONTROLCODE: Dict[str, int] = {
    "release": 0,
    "request": 1,
}

LOCKRESPONSE: Dict[int, str] = {
    0: "failure",
    1: "success",  # or "success exclusive"
    2: "success shared",
    3: "error",
}

REMOTELOCALCONTROLCODE: Dict[str, int] = {
    "disableRemote": 0,
    "enableRemote": 1,
    "disableAndGTL": 2,
    "enableAndGotoRemote": 3,
    "enableAndLockoutLocal": 4,
    "enableAndGTRLLO": 5,
    "justGTL": 6,
}

HEADER_FORMAT = "!2sBBIQ"
# !  = network order,
# 2s = prologue ('HS'),
# B  = message type (unsigned byte),
# B  = control code (unsigned byte),
# I  = message parameter (unsigned int),
# Q  = payload length (unsigned long long)
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)

DEFAULT_MAX_MSG_SIZE = 1 << 20  # from VISA spec

# Async-channel payloads are small (lock strings, error text, an 8 byte size);
# anything larger indicates a broken or hostile peer.
MAX_ASYNC_PAYLOAD = 1 << 20

# Error and diagnostic payloads are short text; keep at most this many bytes.
MAX_ERROR_PAYLOAD = 4096

# Upper bound on how much of a Data payload is peeked/zero-filled per
# iteration of receive() when a termination character is enabled.
TERMCHAR_PEEK_SIZE = 1 << 16


class HiSLIPInterruptedError(Exception):
    """Raised when a pending I/O operation is cancelled via terminate().

    This is the pyvisa-py equivalent of NI-VISA's VI_ERROR_ABORT.
    """

    def __init__(self, message_id: int = 0):
        self.message_id = message_id
        super().__init__(f"HiSLIP I/O terminated (message_id={message_id:#x})")


_MAX_POLL_MS = (1 << 31) - 1


def wait_readable(
    socks: Sequence[socket.socket], timeout: Optional[float]
) -> List[socket.socket]:
    """Return the sockets in 'socks' that are readable within 'timeout' seconds.

    Uses poll() where available, since select() cannot handle file descriptors
    >= FD_SETSIZE (typically 1024).
    """
    if not hasattr(select, "poll"):
        return select.select(list(socks), [], [], timeout)[0]
    poller = select.poll()
    for sock in socks:
        poller.register(sock.fileno(), select.POLLIN)
    # poll() takes a C int of milliseconds, which VI_TMO_INFINITE (0xFFFFFFFF ms)
    # overflows, so clamp to the largest value it accepts (~24.8 days).
    ms = None if timeout is None else min(math.ceil(timeout * 1000), _MAX_POLL_MS)
    events = poller.poll(ms)
    ready = {fd for fd, _ in events}
    return [sock for sock in socks if sock.fileno() in ready]


class CancellableSocket(socket.socket):
    """Socket subclass that supports cross-thread cancellation via select().

    Takes ownership of an existing socket's file descriptor and interposes
    a cancel pipe on recv_into().  When cancel() is called from another
    thread, any blocked recv_into() returns immediately with
    HiSLIPInterruptedError.

    This implements the "self-pipe trick" for viTerminate() support.
    """

    def __init__(self, sock: socket.socket) -> None:
        # Transfer the file descriptor from the original socket.  Socket
        # options (TCP_NODELAY, SO_KEEPALIVE, etc.) are properties of the
        # kernel fd and are preserved across detach/re-attach.  Only
        # Python-level state (timeout) needs explicit transfer.
        family, type_, proto = sock.family, sock.type, sock.proto
        timeout = sock.gettimeout()
        fd = sock.detach()
        super().__init__(family=family, type=type_, proto=proto, fileno=fd)
        self.settimeout(timeout)
        self._cancel_r, self._cancel_w = socket.socketpair()
        self._cancel_r.setblocking(False)
        self._cancel_w.setblocking(False)
        self._cancel_enabled = True

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:
        """Cancellable recv_into using select().

        Blocks until data is available on the underlying socket OR the cancel
        pipe is signalled.  Honours the socket's timeout.
        """
        if not self._cancel_enabled:
            return super().recv_into(buffer, nbytes, flags)
        timeout = self.gettimeout()
        readable = wait_readable([self, self._cancel_r], timeout)
        if not readable:
            raise socket.timeout("timed out")
        if self._cancel_r in readable:
            self.drain_cancel()
            raise HiSLIPInterruptedError(0)
        return super().recv_into(buffer, nbytes, flags)

    def cancel(self) -> None:
        """Signal cancellation — unblocks any pending recv_into()."""
        try:
            self._cancel_w.send(b"\x00")
        except BlockingIOError:
            pass  # already signalled

    def drain_cancel(self) -> None:
        """Drain all bytes from the cancel pipe."""
        try:
            while self._cancel_r.recv(1024):
                pass
        except BlockingIOError:
            pass

    def close(self) -> None:
        self._cancel_r.close()
        self._cancel_w.close()
        super().close()


#########################################################################################


def receive_flush(sock: socket.socket, recv_len: int) -> None:
    """
    receive exactly 'recv_len' bytes from 'sock', honouring the socket's timeout.
    received data is thrown away and nothing is returned
    """
    # limit the size of the recv_buffer to something moderate
    # in order to limit the impact on virtual memory
    recv_buffer = bytearray(min(1 << 20, recv_len))
    bytes_recvd = 0

    while bytes_recvd < recv_len:
        request_size = min(len(recv_buffer), recv_len - bytes_recvd)
        data_len = sock.recv_into(recv_buffer, request_size)
        if data_len == 0:
            raise RuntimeError("Connection was dropped by server.")
        bytes_recvd += data_len


def receive_bounded(
    sock: socket.socket, payload_length: int, limit: int = MAX_ERROR_PAYLOAD
) -> bytes:
    """Receive a payload of 'payload_length' bytes, keeping at most 'limit'.

    The whole payload is consumed from the socket, but only the first 'limit'
    bytes are buffered, so a bogus length from the peer cannot exhaust memory.
    """
    kept = bytes(receive_exact(sock, min(payload_length, limit)))
    receive_flush(sock, payload_length - len(kept))
    return kept


def receive_exact(sock: socket.socket, recv_len: int) -> bytearray:
    """
    receive exactly 'recv_len' bytes from 'sock', honouring the socket's timeout.
    returns a bytearray containing the received data.
    """
    recv_buffer = bytearray(recv_len)
    receive_exact_into(sock, recv_buffer)
    return recv_buffer


def receive_exact_into(sock: socket.socket, recv_buffer: MutableBytesBuffer) -> None:
    """
    receive data from 'sock' to exactly fill 'recv_buffer', honouring the
    socket's timeout.
    """
    view = memoryview(recv_buffer)
    recv_len = len(recv_buffer)
    bytes_recvd = 0

    while bytes_recvd < recv_len:
        request_size = recv_len - bytes_recvd
        data_len = sock.recv_into(view, request_size)
        if data_len == 0:
            raise RuntimeError("Connection was dropped by server.")
        bytes_recvd += data_len
        view = view[data_len:]

    if bytes_recvd > recv_len:
        raise MemoryError("socket.recv_into scribbled past end of recv_buffer")


def receive_header_bytes(sock: socket.socket, partial: bytearray) -> bytes:
    """Receive a full HiSLIP header, preserving progress across failures.

    Bytes already read are accumulated in 'partial', so that if a timeout (or
    cancellation) interrupts the read part-way through, a later call resumes
    where this one stopped instead of losing sync with the stream.
    """
    tmp = bytearray(HEADER_SIZE)
    while len(partial) < HEADER_SIZE:
        data_len = sock.recv_into(tmp, HEADER_SIZE - len(partial))
        if data_len == 0:
            raise RuntimeError("Connection was dropped by server.")
        partial.extend(tmp[:data_len])
    header = bytes(partial)
    partial.clear()
    return header


def send_msg(
    sock: socket.socket,
    msg_type: str,
    control_code: int,
    message_parameter: Optional[int],
    payload: BytesBuffer = b"",
) -> None:
    """Send a message on sock w/ payload."""
    msg = bytearray(
        struct.pack(
            HEADER_FORMAT,
            b"HS",
            MESSAGETYPE[msg_type],
            control_code,
            message_parameter or 0,
            len(payload),
        )
    )
    # txdecode(msg, payload)  # uncomment for debugging
    msg.extend(payload)
    sock.sendall(msg)


class RxHeader:
    """Generic base class for receiving messages.

    specific protocol responses subclass this class.
    """

    def __init__(
        self,
        sock: socket.socket,
        expected_message_type: Optional[str] = None,
        partial: Optional[bytearray] = None,
    ) -> None:
        """receive and decode the HiSLIP message header

        If 'partial' is given, header bytes already received are kept in it
        when the read is interrupted, and reading resumes from there.
        """
        if partial is None:
            self.header: bytes = bytes(receive_exact(sock, HEADER_SIZE))
        else:
            self.header = receive_header_bytes(sock, partial)
        # rxdecode(self.header)  # uncomment for debugging
        (
            prologue,
            msg_type,
            self.control_code,
            self.message_parameter,
            self.payload_length,
        ) = struct.unpack(HEADER_FORMAT, self.header)

        if prologue != b"HS":
            # XXX we should send a 'Fatal Error' to the server, close the
            # sockets, then raise an exception
            raise RuntimeError("protocol synchronization error")

        if msg_type not in MESSAGETYPE_STR:
            # XXX we should send 'Unrecognized message type' to the
            #     server and discard this packet plus any payload.
            raise RuntimeError("unrecognized message type: %d" % msg_type)

        self.msg_type = MESSAGETYPE_STR[msg_type]

        if expected_message_type is not None and self.msg_type != expected_message_type:
            # XXX we should send an 'Error: Unidentified Error' to the server
            # and discard this packet plus any payload
            payload = ""
            if self.payload_length > 0:
                # Read a bounded snippet for the message; discard the rest
                # without buffering it.
                snippet = receive_bounded(sock, self.payload_length, 256)
                payload = ": " + snippet.decode("ascii", errors="replace")
            raise RuntimeError(
                "expected message type '%s', received '%s%s'"
                % (expected_message_type, self.msg_type, payload)
            )

        if self.msg_type == "DataEnd" or self.msg_type == "Data":
            self._check_fields(control_code=0)
            self.message_id = self.message_parameter

    def _check_fields(
        self,
        control_code: Optional[int] = None,
        message_parameter: Optional[int] = None,
        payload_length: Optional[int] = None,
    ) -> None:
        """Raise RuntimeError if a header field differs from what the spec fixes."""
        for name, expected in (
            ("control_code", control_code),
            ("message_parameter", message_parameter),
            ("payload_length", payload_length),
        ):
            actual = getattr(self, name)
            if expected is not None and actual != expected:
                raise RuntimeError(
                    f"invalid {self.msg_type} message: {name} is {actual}, "
                    f"expected {expected}"
                )


class InitializeResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "InitializeResponse")
        self._check_fields(payload_length=0)
        self.overlap = bool(self.control_code)
        self.version, self.session_id = struct.unpack("!4xHH8x", self.header)


class AsyncInitializeResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncInitializeResponse")
        self._check_fields(control_code=0, payload_length=0)
        # Read the Message Parameter, it starts 4 bytes into the header and is 4 bytes long.
        # Followed by 8 bytes of padding, since payload_length == 0
        message_param = struct.unpack("!4x2s2s8x", self.header)
        self.server_capabilities = message_param[0]
        self.vendor_id = message_param[1]
        # Server capabilities:
        # "If bit 0 is set the secure connection capability is supported."
        # but we do not support secure connection (yet). So this is unused for now.


class AsyncMaxMsgSizeResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncMaxMsgSizeResponse")
        self._check_fields(control_code=0, message_parameter=0, payload_length=8)
        payload = receive_exact(sock, self.payload_length)
        self.max_msg_size = struct.unpack("!Q", payload)[0]


class AsyncDeviceClearAcknowledge(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncDeviceClearAcknowledge")
        self.feature_bitmap = self.control_code
        self._check_fields(message_parameter=0, payload_length=0)


class AsyncInterrupted(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncInterrupted")
        self._check_fields(control_code=0, payload_length=0)
        self.message_id = self.message_parameter


class AsyncLockInfoResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncLockInfoResponse")
        self.exclusive_lock = self.control_code  # 0: no lock, 1: lock granted
        self.clients_holding_locks = self.message_parameter
        self._check_fields(payload_length=0)


class AsyncLockResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncLockResponse")
        self.lock_response = LOCKRESPONSE.get(
            self.control_code, f"unknown ({self.control_code})"
        )
        self._check_fields(message_parameter=0, payload_length=0)


class AsyncRemoteLocalResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncRemoteLocalResponse")
        self._check_fields(control_code=0, message_parameter=0, payload_length=0)


class AsyncServiceRequest(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncServiceRequest")
        self.server_status = self.control_code
        self._check_fields(message_parameter=0, payload_length=0)


class AsyncStatusResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncStatusResponse")
        self.server_status = self.control_code
        self._check_fields(message_parameter=0, payload_length=0)


@dataclass(frozen=True, slots=True)
class AsyncMessage:
    msg_type: str
    control_code: int
    message_parameter: int
    payload: bytes


@dataclass
class _PendingRequest:
    expected_response: str
    response: Optional[AsyncMessage] = None
    error: Optional[Exception] = None
    done: bool = False
    abandoned: bool = False


class AsyncChannel:
    """Own the async HiSLIP socket and dispatch unsolicited messages."""

    def __init__(
        self,
        sock: socket.socket,
        event_callback: Optional[Callable[[int], None]] = None,
        interrupt_callback: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._sock = sock
        self._event_callback = event_callback
        self._interrupt_callback = interrupt_callback
        self._send_lock = threading.Lock()
        self._state_lock = threading.Condition()
        self._pending_requests: Dict[str, Deque[_PendingRequest]] = defaultdict(deque)
        self._failure: Optional[Exception] = None
        self._device_clear_in_progress = False
        self._stop = threading.Event()
        self._event_queue: queue.Queue[Optional[int]] = queue.Queue()
        self._event_thread: Optional[threading.Thread] = None
        if self._event_callback is not None:
            self._event_thread = threading.Thread(
                target=self._dispatch_events, daemon=True
            )
            self._event_thread.start()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._fail_pending(lambda: RuntimeError("async channel closed"), terminal=True)
        self._event_queue.put(None)
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        current_thread = threading.current_thread()
        if self._thread.is_alive() and self._thread is not current_thread:
            self._thread.join(timeout=1.0)
        if (
            self._event_thread is not None
            and self._event_thread.is_alive()
            and self._event_thread is not current_thread
        ):
            self._event_thread.join(timeout=1.0)
        try:
            self._sock.close()
        except Exception:
            pass

    def begin_device_clear(self) -> None:
        with self._state_lock:
            self._device_clear_in_progress = True
        while True:
            try:
                event = self._event_queue.get_nowait()
            except queue.Empty:
                break
            if event is None:
                self._event_queue.put(None)
                break

    def end_device_clear(self) -> None:
        with self._state_lock:
            self._device_clear_in_progress = False

    def submit(
        self,
        msg_type: str,
        control_code: int,
        message_parameter: int,
        payload: bytes = b"",
        expected_response: Optional[str] = None,
    ) -> _PendingRequest:
        """Send a request and return a handle to wait for its response."""
        if expected_response is None:
            raise ValueError("expected_response is required for async requests")

        pending = _PendingRequest(expected_response)
        try:
            with self._send_lock:
                with self._state_lock:
                    if self._failure is not None:
                        raise RuntimeError(
                            f"async channel failed: {self._failure}"
                        ) from self._failure
                    if self._stop.is_set():
                        raise RuntimeError("async channel closed")
                    self._pending_requests[expected_response].append(pending)
                try:
                    send_msg(
                        self._sock,
                        msg_type,
                        control_code,
                        message_parameter,
                        payload,
                    )
                except Exception:
                    self._fail_pending(
                        lambda: RuntimeError("async channel send failed"),
                        terminal=True,
                    )
                    raise
        except BaseException:
            self._abandon(pending)
            raise
        return pending

    def wait(
        self, pending: _PendingRequest, abandon_on_interrupt: bool = True
    ) -> AsyncMessage:
        """Wait for the response to a submitted request.

        If the wait is cut short, the request is abandoned (its late response
        is discarded), except that with 'abandon_on_interrupt' False a
        KeyboardInterrupt leaves it pending so the caller can wait again.
        """
        timeout = self._sock.gettimeout()
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        try:
            with self._state_lock:
                while not pending.done:
                    if deadline is None:
                        self._state_lock.wait()
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._state_lock.wait(remaining)

                if not pending.done:
                    pending.abandoned = True
                    raise socket.timeout("timed out")

                if pending.error is not None:
                    raise pending.error
                response = pending.response
                assert response is not None
                return response
        except KeyboardInterrupt:
            if abandon_on_interrupt:
                self._abandon(pending)
            raise
        except BaseException:
            self._abandon(pending)
            raise

    def _abandon(self, pending: _PendingRequest) -> None:
        with self._state_lock:
            if not pending.done:
                pending.abandoned = True

    def request(
        self,
        msg_type: str,
        control_code: int,
        message_parameter: int,
        payload: bytes = b"",
        expected_response: Optional[str] = None,
    ) -> AsyncMessage:
        pending = self.submit(
            msg_type, control_code, message_parameter, payload, expected_response
        )
        return self.wait(pending)

    def _read_exact(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            if self._stop.is_set():
                raise OSError("async channel stopped")
            readable = wait_readable([self._sock], 0.5)
            if not readable:
                continue
            chunk = self._sock.recv(size - len(data))
            if not chunk:
                raise RuntimeError("async channel closed")
            data.extend(chunk)
        return bytes(data)

    def _read_message(self) -> AsyncMessage:
        header = self._read_exact(HEADER_SIZE)
        prologue, msg_type, control_code, message_parameter, payload_length = (
            struct.unpack(HEADER_FORMAT, header)
        )

        if prologue != b"HS":
            raise RuntimeError("protocol synchronization error on async channel")

        if msg_type not in MESSAGETYPE_STR:
            raise RuntimeError("unrecognized async message type: %d" % msg_type)

        if payload_length > MAX_ASYNC_PAYLOAD:
            raise RuntimeError(
                f"async message payload too large: {payload_length} bytes"
            )
        payload = self._read_exact(payload_length) if payload_length else b""
        return AsyncMessage(
            msg_type=MESSAGETYPE_STR[msg_type],
            control_code=control_code,
            message_parameter=message_parameter,
            payload=payload,
        )

    def _deliver_event(self, message: AsyncMessage) -> None:
        if (
            message.msg_type == "AsyncServiceRequest"
            and self._event_callback is not None
        ):
            self._event_queue.put(message.control_code)

    def _dispatch_events(self) -> None:
        while True:
            status_byte = self._event_queue.get()
            if status_byte is None:
                break
            # When _stop is set, the dispatcher skips queued callbacks.
            # close() also puts a None sentinel on the queue; because the queue is FIFO,
            # the dispatcher eventually consumes it and breaks out of the loop.
            # The continue here therefore drains and discards queued events until shutdown reaches the sentinel.
            if self._stop.is_set():
                continue
            with self._state_lock:
                discard_event = self._device_clear_in_progress
            if discard_event:
                continue
            try:
                assert self._event_callback is not None
                self._event_callback(status_byte)
            except Exception:
                LOGGER.exception("Error handling async service request")

    def _deliver_interrupt(self, message: AsyncMessage) -> None:
        if self._interrupt_callback is None:
            return
        try:
            self._interrupt_callback(message.message_parameter)
        except Exception:
            LOGGER.exception("Error handling async interruption")

    def _complete_pending(self, message: AsyncMessage) -> bool:
        with self._state_lock:
            requests = self._pending_requests.get(message.msg_type)
            if not requests:
                return False
            pending = requests.popleft()
            if not pending.abandoned:
                pending.response = message
                pending.done = True
            self._state_lock.notify_all()
            return True

    def _fail_pending(
        self, error_factory: Callable[[], Exception], terminal: bool = False
    ) -> None:
        with self._state_lock:
            if terminal and self._failure is None:
                self._failure = error_factory()
            for msg_type, requests in list(self._pending_requests.items()):
                kept: Deque[_PendingRequest] = deque()
                for pending in requests:
                    if not pending.abandoned:
                        pending.error = error_factory()
                        pending.done = True
                    elif not terminal:
                        # A late reply to a timed-out request must still be
                        # matched to it, not to a later request.
                        kept.append(pending)
                if kept:
                    self._pending_requests[msg_type] = kept
                else:
                    del self._pending_requests[msg_type]
            self._state_lock.notify_all()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                message = self._read_message()
            except socket.timeout:
                continue
            except OSError:
                if not self._stop.is_set():
                    self._fail_pending(
                        lambda: RuntimeError("async channel closed"), terminal=True
                    )
                break
            except Exception as e:
                if not self._stop.is_set():
                    LOGGER.exception(
                        f"Async channel reader stopped due to protocol error: {e}"
                    )
                    self._fail_pending(
                        lambda: RuntimeError("async channel protocol error"),
                        terminal=True,
                    )
                break

            if message.msg_type == "AsyncInterrupted":
                # When the client receives Interrupted or AsyncInterrupted, it shall clear any whole or partial server messages
                # that have been validated per rules 1 and 2.
                # If the client initially detects AsyncInterrupted, it shall also discard any further Data or DataEND messages
                # from the server until Interrupted is encountered.
                # If the client detects Interrupted before it detects AsyncInterrupted, the client shall not send any further
                # messages until AsyncInterrupted is received.
                self._fail_pending(
                    lambda: HiSLIPInterruptedError(message.message_parameter)
                )
                self._deliver_interrupt(message)
                continue

            if message.msg_type == "FatalError":
                error = FATALERRORMESSAGE.get(
                    message.control_code,
                    f"device-defined error {message.control_code}",
                )
                error_message = message.payload.decode(errors="replace")
                self._fail_pending(
                    lambda: RuntimeError(
                        f"HiSLIP fatal error {error}: {error_message}"
                    ),
                    terminal=True,
                )
                break

            if self._complete_pending(message):
                continue

            if message.msg_type in {"AsyncServiceRequest"}:
                with self._state_lock:
                    if not self._device_clear_in_progress:
                        self._deliver_event(message)
                continue

            LOGGER.debug("Ignoring unsolicited async message %s", message.msg_type)


class DeviceClearAcknowledge(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "DeviceClearAcknowledge")
        self.feature_bitmap = self.control_code
        self._check_fields(message_parameter=0, payload_length=0)


class Interrupted(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "Interrupted")
        self._check_fields(control_code=0, payload_length=0)
        self.message_id = self.message_parameter


class Error(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "Error")
        self.error_code = ERRORMESSAGE.get(
            self.control_code, f"device-defined error {self.control_code}"
        )
        self._check_fields(message_parameter=0)
        self.error_message = receive_bounded(sock, self.payload_length)


class FatalError(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "FatalError")
        self.error_code = FATALERRORMESSAGE.get(
            self.control_code, f"device-defined error {self.control_code}"
        )
        self._check_fields(message_parameter=0)
        self.error_message = receive_bounded(sock, self.payload_length)


class Instrument:
    """
    this is the principal export from this module.  it opens up a HiSLIP
    connection to the instrument at the specified IP address.
    """

    # Set when a receive() was aborted by KeyboardInterrupt; the next outgoing
    # message first runs a device clear (see resync_if_needed).
    _needs_resync: bool = False

    # Progress of an interrupted device-clear handshake, so that a retry
    # resumes where it stopped instead of repeating steps the server has
    # already seen (a second AsyncDeviceClear during a clear is never
    # acknowledged). 0: not started, 1: AsyncDeviceClear sent, 2: it was
    # acknowledged, 3: DeviceClearComplete sent.
    # Reply tracking, to recognize the Interrupted a server sends when a new
    # message arrives while the reply to an earlier one is still unread.
    # _response_outstanding: a query/trigger was sent and its END not yet read.
    # _stale_interrupt_expected: a message was sent while that was the case.
    _response_outstanding: bool = False
    _stale_interrupt_expected: bool = False

    _resync_stage: int = 0
    _resync_pending: Optional[_PendingRequest] = None
    _resync_feature: int = 0
    _resync_ack: Optional[int] = None

    def __init__(
        self,
        ip_addr: str,
        open_timeout: Optional[float] = None,
        timeout: Optional[float] = None,
        port: int = PORT,
        sub_address: str = "hislip0",
        event_callback: Optional[Callable[[int], None]] = None,
        interrupt_callback: Optional[Callable[[int], None]] = None,
    ) -> None:
        # init transaction:
        #     C->S: Initialize
        #     S->C: InitializeResponse
        #     C->S: AsyncInitialize
        #     S->C: AsyncInitializeResponse

        timeout = timeout or 5.0
        # ``open_timeout`` bounds the connection attempt on both channels, as it
        # does for the other TCP transports.
        connecting = connect_timeout(open_timeout)

        # Header bytes received so far on the sync channel, kept so that a
        # timeout in the middle of a header does not desynchronize the stream.
        self._rx_partial = bytearray()

        # open the synchronous socket and send an initialize packet
        raw_sync: Optional[socket.socket] = None
        raw_async: Optional[socket.socket] = None
        channel: Optional[AsyncChannel] = None
        try:
            # create_connection resolves the host and so supports IPv6 too.
            raw_sync = socket.create_connection((ip_addr, port), timeout=connecting)
            raw_sync.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            # Wrap with CancellableSocket for viTerminate() support.
            # The wrapper interposes select() on recv_into() so that a cancel()
            # call from another thread can unblock a pending read.
            self._sync: CancellableSocket = CancellableSocket(raw_sync)

            init = self.initialize(sub_address=sub_address.encode("ascii"))
            if init.overlap != 0:
                LOGGER.debug("HiSLIP server prefers overlap = %d", init.overlap)
            # We set the user timeout once we managed to initialize the connection.
            self._sync.settimeout(timeout)

            # open the asynchronous socket and send an initialize packet
            raw_async = socket.create_connection((ip_addr, port), timeout=connecting)
            self._async = raw_async
            raw_async.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._async_init = self.async_initialize(session_id=init.session_id)
            # We set the user timeout once we managed to initialize the connection.
            raw_async.settimeout(timeout)

            channel = AsyncChannel(
                raw_async,
                event_callback=event_callback,
                interrupt_callback=interrupt_callback,
            )
            self._async_channel = channel
            # The thread is started in the AsyncChannel constructor,
            # so we don't need to start it here.

            # initialize variables
            self.max_msg_size = DEFAULT_MAX_MSG_SIZE
            self.keepalive = False
            self.timeout = timeout
            self._rmt = 0
            self._message_id = 0xFFFF_FF00
            self._last_message_id: Optional[int] = None
            self._feature_bitmap = 0
            self._msg_type: str = ""
            self._payload_remaining: int = 0
            self._last_read_rmt = False
            self._last_read_termchar = False
            self._receiving = threading.Event()
            self._receive_state_lock = threading.Lock()
            self._status_query_lock = threading.Lock()
        except BaseException:
            # Do not leak sockets (or the reader thread) if opening fails.
            if channel is not None:
                channel.close()
            for sock in (raw_async, getattr(self, "_sync", None), raw_sync):
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            raise

    # ================ #
    # MEMBER FUNCTIONS #
    # ================ #

    def close(self) -> None:
        self._async_channel.close()
        self._sync.close()

    @property
    def timeout(self) -> float:
        """Timeout value in seconds for both the sync and async sockets"""
        return self._timeout

    @timeout.setter
    def timeout(self, val: float) -> None:
        """Timeout value in seconds for both the sync and async sockets"""
        self._timeout = val
        self._sync.settimeout(self._timeout)
        self._async.settimeout(self._timeout)

    @property
    def max_msg_size(self) -> int:
        """Maximum HiSLIP message size in bytes."""
        return self._max_msg_size

    @max_msg_size.setter
    def max_msg_size(self, size: int) -> None:
        self._max_msg_size = self.async_maximum_message_size(size)

    @property
    def last_message_id(self) -> Optional[int]:
        return self._last_message_id

    @last_message_id.setter
    def last_message_id(self, message_id: Optional[int]) -> None:
        """Re-set last message id and related attributes"""
        self._last_message_id = message_id
        self._rmt = 0
        self._payload_remaining = 0
        self._msg_type = ""
        self._last_read_rmt = False
        self._last_read_termchar = False

    def _message_id_for_async_request(self) -> int:
        message_id = self.last_message_id
        if message_id is not None:
            return message_id
        return (self._message_id - 2) & 0xFFFF_FFFF

    @property
    def feature_bitmap(self) -> int:
        return self._feature_bitmap

    @property
    def keepalive(self) -> bool:
        """Status of the TCP keepalive.

        Keepalive is on/off for both the sync and async sockets

        If a connection is dropped as a result of “keepalives”, the error code
        VI_ERROR_CONN_LOST is returned to current and subsequent I/O
        calls on the session.

        """
        return self._keepalive

    @keepalive.setter
    def keepalive(self, keepalive: bool) -> None:
        self._keepalive = bool(keepalive)
        self._sync.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, bool(keepalive))
        self._async.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, bool(keepalive))

    @property
    def nodelay(self) -> bool:
        """Whether the Nagle algorithm is disabled on both sockets."""
        return bool(self._sync.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))

    @nodelay.setter
    def nodelay(self, nodelay: bool) -> None:
        self._sync.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, bool(nodelay))
        self._async.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, bool(nodelay))

    def send(self, data: BytesBuffer, send_end: bool = True) -> int:
        """Send the data on the synchronous channel.

        More than one packet may be necessary in order
        to not exceed max_payload_size.
        """
        # print(f"send({data=})")  # uncomment for debugging
        self.resync_if_needed()
        data_view = memoryview(data).cast("B")
        total_bytes = num_bytes_to_send = data_view.nbytes
        max_payload_size = self._max_msg_size - HEADER_SIZE
        if max_payload_size <= 0:
            raise RuntimeError(
                f"unusable HiSLIP maximum message size {self._max_msg_size}"
            )

        # An empty message is still a message: it carries the END indication.
        if num_bytes_to_send == 0 and send_end:
            self._send_data_end_packet(data_view)
            return 0

        # send the data in chunks of max_payload_size bytes at a time
        while num_bytes_to_send > 0:
            if num_bytes_to_send <= max_payload_size:
                assert len(data_view) == num_bytes_to_send
                if send_end:
                    self._send_data_end_packet(data_view)
                else:
                    self._send_data_packet(data_view)
                bytes_sent = num_bytes_to_send
            else:
                self._send_data_packet(data_view[:max_payload_size])
                bytes_sent = max_payload_size

            data_view = data_view[bytes_sent:]
            num_bytes_to_send -= bytes_sent

        return total_bytes

    def receive(
        self,
        max_len: int = 4096,
        termination_char: Optional[int] = None,
        suppress_end: bool = False,
    ) -> bytes:
        """Receive data on the synchronous channel.

        Terminate after max_len bytes, an enabled termination character, or
        an unsuppressed DataEnd message.
        """

        # receive data, terminating after len(recv_buffer) bytes or
        # after receiving a DataEnd message.
        #
        # note the use of receive_exact_into (which calls socket.recv_into),
        # avoiding unnecessary copies.
        #
        with self._receive_state_lock:
            # Discard a stale cancellation left by a terminate() that raced
            # with the end of a previous receive().
            self._sync.drain_cancel()
            self._receiving.set()
        try:
            # This is the result of this VISA read call. The call may span
            # multiple counted HiSLIP Data payloads, but must stop at max_len or an enabled termination character.

            # This is the receive buffer that will accumulate the incoming data.
            recv_buffer = bytearray()

            term_byte = (
                bytes((termination_char,)) if termination_char is not None else None
            )
            self._last_read_rmt = False
            self._last_read_termchar = False

            while len(recv_buffer) < max_len:
                if self._payload_remaining <= 0:
                    if self._msg_type == "DataEnd":
                        self._rmt = 1
                        self._last_read_rmt = True
                        self._msg_type = ""
                        if not suppress_end:
                            break
                    self._msg_type, self._payload_remaining = self._next_data_header()

                # Grow the receive buffer if needed
                start = len(recv_buffer)
                request_size = min(self._payload_remaining, max_len - start)
                if term_byte is not None:
                    request_size = min(request_size, TERMCHAR_PEEK_SIZE)
                recv_buffer.extend(b"\x00" * request_size)

                if request_size == 0:
                    # Empty payload (e.g. a bare DataEnd): nothing to read.
                    received = 0
                elif term_byte is None:
                    # No termination character, just receive the exact number of bytes requested.
                    self._receive_payload_into(
                        memoryview(recv_buffer)[start : start + request_size]
                    )
                    received = request_size
                else:
                    # There is a termination character, so we need to peek into the socket to check for it.
                    peeked = self._sync.recv_into(
                        memoryview(recv_buffer)[start : start + request_size],
                        request_size,
                        socket.MSG_PEEK,
                    )
                    if peeked == 0:
                        raise RuntimeError("Connection was dropped by server.")
                    term_index = recv_buffer.find(term_byte, start, start + peeked)
                    received = term_index - start + 1 if term_index >= 0 else peeked
                    self._receive_payload_into(
                        memoryview(recv_buffer)[start : start + received]
                    )
                    del recv_buffer[start + received :]
                    self._last_read_termchar = term_index >= 0

                reached_end = (
                    self._payload_remaining == 0 and self._msg_type == "DataEnd"
                )
                # HiSLIP DataEnd carries the END indication (RMT); VISA reads
                # may also finish on count or termination character (§6.1.1).
                if reached_end:
                    self._rmt = 1
                    self._last_read_rmt = True
                    self._msg_type = ""

                if self._last_read_termchar or (reached_end and not suppress_end):
                    break

            if len(recv_buffer) > max_len:
                raise MemoryError("scribbled past end of recv_buffer")

            if self._last_read_rmt:
                # The whole response has been read.
                self._response_outstanding = False
                self._stale_interrupt_expected = False
            return bytes(recv_buffer)
        except KeyboardInterrupt:
            # The user abandoned this transfer, but the instrument may still be
            # sending (or have yet to start sending) the response. Remember to
            # clear the device before the next message goes out, so the old
            # response is dropped instead of being read and flushed. This is
            # deferred (not done here) so that a second Ctrl-C cannot interrupt
            # the cleanup half-way, and the data stays readable until then.
            self._needs_resync = True
            raise
        finally:
            with self._receive_state_lock:
                self._receiving.clear()

    def _receive_payload_into(self, view: memoryview) -> None:
        """Fill 'view' from the current payload, tracking what remains.

        _payload_remaining is updated as bytes arrive, so that a timeout or
        cancellation part-way through leaves it consistent with the stream.
        """
        while len(view) > 0:
            data_len = self._sync.recv_into(view, len(view))
            if data_len == 0:
                raise RuntimeError("Connection was dropped by server.")
            self._payload_remaining -= data_len
            view = view[data_len:]

    def _read_header(self) -> RxHeader:
        """Receive a header on the sync channel, resuming a partial read."""
        return RxHeader(self._sync, partial=self._rx_partial)

    def _next_data_header(self) -> Tuple[str, int]:
        """
        receive the next data header (either Data or DataEnd), check the
        message_id, and return the msg_type and payload_length.
        """
        while True:
            header = self._read_header()

            if header.msg_type in ("Data", "DataEnd"):
                # When receiving Data messages if the MessageID is not 0xffff ffff,
                # then verify that the MessageID indicated in the Data message is
                # the MessageID that the client sent to the server with the most
                # recent Data, DataEND or Trigger message.
                #
                # If the MessageIDs do not match, the client shall clear any Data
                # responses already buffered and discard the offending Data message

                if (
                    header.message_parameter == 0xFFFF_FFFF
                    or header.message_parameter == self.last_message_id
                ):
                    break

            if header.msg_type == "Interrupted":
                if self._stale_interrupt_expected:
                    # An earlier response was left unread (read abandoned,
                    # e.g. by KeyboardInterrupt or a timeout) and a new message
                    # was sent. The server discards the old response and sends
                    # Interrupted, then replies to the new message. Servers
                    # disagree on the MessageID it carries (the interrupted
                    # message for some, the newest one for others), so it is
                    # not used. Keep reading for the reply to the new message.
                    self._stale_interrupt_expected = False
                    LOGGER.debug(
                        "Discarding Interrupted (id %#x) for an abandoned response "
                        "(current message %s)",
                        header.message_parameter,
                        None
                        if self.last_message_id is None
                        else f"{self.last_message_id:#x}",
                    )
                else:
                    # Server sent Interrupted in response to AsyncDeviceClear.
                    # Per IVI-6.1, the client should discard buffered data and
                    # signal the abort to the caller.
                    raise HiSLIPInterruptedError(header.message_parameter)

            # we're out of sync.  flush this message and continue.
            self._flush_payload(header.payload_length)

        return header.msg_type, header.payload_length

    def device_clear(self) -> None:
        self._perform_device_clear()
        # reset messageID and resume normal opreation
        self._message_id = 0xFFFF_FF00
        self.last_message_id = None
        self._reset_response_tracking()

    def _perform_device_clear(self) -> None:
        self._async_channel.begin_device_clear()
        try:
            feature = self.async_device_clear()
            self._feature_bitmap = self.device_clear_complete(feature)
        finally:
            self._async_channel.end_device_clear()

    def terminate(self) -> None:
        """Cancel a pending I/O operation on the synchronous channel.

        Implements viTerminate() for HiSLIP sessions.  Writes to the cancel
        pipe, which causes any blocked recv_into() in the CancellableSocket
        to return immediately with HiSLIPInterruptedError (mapped to
        VI_ERROR_ABORT at the session layer).

        Thread-safe: may be called from any thread while another thread is
        blocked in receive().

        If no receive() is currently in progress, this is a no-op (matching
        the behavior of Keysight VISA's viTerminate on idle sessions).

        After the blocked operation returns, the caller MUST call
        complete_terminate() to reset the HiSLIP protocol state before
        performing further I/O on this session.
        """
        with self._receive_state_lock:
            if self._receiving.is_set():
                self._sync.cancel()

    def resync_if_needed(self) -> bool:
        """Clear the device if a previous receive() was interrupted by Ctrl-C.

        Returns True if a device clear was performed. The flag is only reset
        once the clear completes, so an interrupted or failed attempt is
        retried by the next call.
        """
        if not self._needs_resync:
            return False
        # The position in the sync stream is tracked exactly (header bytes
        # received so far and the remaining payload), so unlike after
        # terminate() there is no need to drain raw bytes, which could stop in
        # the middle of a message while the server is still streaming.
        self._clear_device_and_resync(drain_socket=False)
        self._needs_resync = False
        return True

    def complete_terminate(self) -> None:
        """Reset HiSLIP protocol state after terminate().

        Must be called after terminate() and after the blocked I/O thread
        has returned.  Performs a full HiSLIP device clear to re-sync the
        synchronous channel:

        1. Drain the cancel pipe (so it doesn't interfere with reads)
        2. Drain any partial/garbled data from the sync socket buffer
        3. Full HiSLIP AsyncDeviceClear → Interrupted → DeviceClearComplete
        4. Reset message counters
        """
        self._clear_device_and_resync(drain_socket=True)

    def _clear_device_and_resync(self, drain_socket: bool) -> None:
        """Device clear that leaves the sync channel at a message boundary.

        With 'drain_socket', bytes already buffered in the socket are thrown
        away first (they may start mid-message). Without it, the remaining
        payload and any partial header are consumed from the stream instead.
        """
        # 1. Drain the cancel pipe
        self._sync.drain_cancel()

        # Disable cancellation for all cleanup I/O — we don't want the
        # cancel pipe interfering with the device-clear handshake.
        self._sync._cancel_enabled = False
        try:
            if drain_socket:
                # 2. Drain any bytes left in the sync socket buffer.
                #    After terminate() interrupted a read mid-stream, there may be
                #    partial HiSLIP message data in the buffer.
                self._sync.setblocking(False)
                try:
                    while True:
                        try:
                            chunk = self._sync.recv(65536)
                            if not chunk:
                                break
                        except BlockingIOError:
                            break
                finally:
                    self._sync.setblocking(True)
                    self._sync.settimeout(self._timeout)
                self._rx_partial.clear()
                self._payload_remaining = 0
                self._msg_type = ""
            else:
                # 2. Finish consuming the message we were part-way through.
                self._discard_pending_sync_payload()

            # 3. Full device clear: AsyncDeviceClear → Interrupted →
            #    DeviceClearComplete → DeviceClearAcknowledge
            self._async_channel.begin_device_clear()
            try:
                self._run_device_clear_handshake()
            finally:
                self._async_channel.end_device_clear()
        except KeyboardInterrupt:
            # Leave the handshake progress in place and make the next outgoing
            # message resume it.
            self._needs_resync = True
            raise
        except Exception:
            self._reset_resync_progress()
            raise
        finally:
            self._sync._cancel_enabled = True

        # 4. Reset all protocol state
        self._message_id = 0xFFFF_FF00
        self.last_message_id = None
        self._reset_response_tracking()

    def _reset_resync_progress(self) -> None:
        self._resync_stage = 0
        self._resync_pending = None
        self._resync_feature = 0
        self._resync_ack = None

    def _run_device_clear_handshake(self) -> None:
        """AsyncDeviceClear ... DeviceClearAcknowledge, resumable by stage."""
        if self._resync_stage < 2:
            if self._resync_pending is None:
                self._resync_pending = self._async_channel.submit(
                    "AsyncDeviceClear",
                    0,
                    0,
                    expected_response="AsyncDeviceClearAcknowledge",
                )
                self._resync_stage = 1
            response = self._async_channel.wait(
                self._resync_pending, abandon_on_interrupt=False
            )
            self._resync_feature = response.control_code
            self._resync_pending = None
            self._resync_stage = 2

        if self._resync_stage < 3:
            # Read from the sync channel until we get the Interrupted
            # message. The server sends it after acknowledging the clear.
            saved_timeout = self._sync.gettimeout()
            self._sync.settimeout(2.0)
            try:
                while True:
                    header = self._read_header()
                    if header.msg_type == "Interrupted":
                        break
                    self._flush_payload(header.payload_length)
            except socket.timeout:
                # DeviceClearComplete still resets the protocol if the
                # server does not send Interrupted.
                pass
            finally:
                self._sync.settimeout(saved_timeout)

            self._resync_ack = self._receive_device_clear_ack(wait=False)
            send_msg(self._sync, "DeviceClearComplete", self._resync_feature, 0)
            self._resync_stage = 3

        final_feature_bitmap = self._resync_ack
        if final_feature_bitmap is None:
            final_feature_bitmap = self._receive_device_clear_ack(wait=True)
        if final_feature_bitmap is None:
            raise RuntimeError("no DeviceClearAcknowledge received")
        self._feature_bitmap = final_feature_bitmap
        self._reset_resync_progress()

    def initialize(
        self,
        version: tuple = (1, 0),
        vendor_id: bytes = b"xx",
        sub_address: bytes = b"hislip0",
    ) -> InitializeResponse:
        """
        perform an Initialize transaction.
        returns the InitializeResponse header.
        """
        major, minor = version
        header = struct.pack(
            "!2sBBBB2sQ",
            b"HS",
            MESSAGETYPE["Initialize"],
            0,
            major,
            minor,
            vendor_id,
            len(sub_address),
        )
        # txdecode(header, sub_address)  # uncomment for debugging
        self._sync.sendall(header + sub_address)
        return InitializeResponse(self._sync)

    def async_initialize(self, session_id: int) -> AsyncInitializeResponse:
        """
        perform an AsyncInitialize transaction.
        returns the AsyncInitializeResponse header.
        """
        send_msg(self._async, "AsyncInitialize", 0, session_id)
        return AsyncInitializeResponse(self._async)

    def async_maximum_message_size(self, size: int) -> int:
        """
        perform an AsyncMaxMsgSize transaction.
        returns the max_msg_size from the AsyncMaxMsgSizeResponse packet.
        """
        # maximum_message_size transaction:
        #     C->S: AsyncMaxMsgSize
        #     S->C: AsyncMaxMsgSizeResponse
        payload = struct.pack("!Q", size)
        response = self._async_channel.request(
            "AsyncMaxMsgSize",
            0,
            0,
            payload,
            expected_response="AsyncMaxMsgSizeResponse",
        )
        if len(response.payload) != 8:
            raise RuntimeError(
                f"invalid AsyncMaxMsgSizeResponse payload length {len(response.payload)}"
            )
        return struct.unpack("!Q", response.payload)[0]

    def async_lock_status(self) -> Tuple[int, int]:
        """
        perform an AsyncLockInfo transaction.
        returns (exclusive_lock, clients_holding_locks) from the
        AsyncLockInfoResponse packet: whether an exclusive lock is granted
        (0 or 1) and how many clients hold a lock (exclusive or shared).
        """
        # async_lock_info transaction:
        #     C->S: AsyncLockInfo
        #     S->C: AsyncLockInfoResponse
        response = self._async_channel.request(
            "AsyncLockInfo",
            0,
            0,
            expected_response="AsyncLockInfoResponse",
        )
        return response.control_code, response.message_parameter

    def async_lock_info(self) -> int:
        """
        perform an AsyncLockInfo transaction.
        returns the exclusive_lock from the AsyncLockInfoResponse packet.
        """
        return self.async_lock_status()[0]

    def async_lock_request(self, timeout_ms: int, lock_string: str = "") -> str:
        """
        perform an AsyncLock request transaction.
        returns the lock_response from the AsyncLockResponse packet.
        """
        # async_lock transaction:
        #     C->S: AsyncLock
        #     S->C: AsyncLockResponse
        ctrl_code = LOCKCONTROLCODE["request"]
        response = self._async_channel.request(
            "AsyncLock",
            ctrl_code,
            timeout_ms,
            lock_string.encode(),
            expected_response="AsyncLockResponse",
        )
        return LOCKRESPONSE.get(
            response.control_code, f"unknown ({response.control_code})"
        )

    def async_lock_release(self) -> str:
        """
        perform an AsyncLock release transaction.
        returns the lock_response from the AsyncLockResponse packet.
        """
        # async_lock transaction:
        #     C->S: AsyncLock
        #     S->C: AsyncLockResponse
        ctrl_code = LOCKCONTROLCODE["release"]
        response = self._async_channel.request(
            "AsyncLock",
            ctrl_code,
            self._message_id_for_async_request(),
            expected_response="AsyncLockResponse",
        )
        return LOCKRESPONSE.get(
            response.control_code, f"unknown ({response.control_code})"
        )

    def async_remote_local_control(self, remotelocalcontrol: str) -> None:
        """
        perform an AsyncRemoteLocalControl transaction.
        """
        # remote_local transaction:
        #     C->S: AsyncRemoteLocalControl
        #     S->C: AsyncRemoteLocalResponse
        ctrl_code = REMOTELOCALCONTROLCODE[remotelocalcontrol]
        self._async_channel.request(
            "AsyncRemoteLocalControl",
            ctrl_code,
            self._message_id_for_async_request(),
            expected_response="AsyncRemoteLocalResponse",
        )

    def async_status_query(self) -> int:
        """
        perform an AsyncStatusQuery transaction.
        returns the server_status from the AsyncStatusResponse packet.
        """
        # async_status_query transaction:
        #     C->S: AsyncStatusQuery
        #     S->C: AsyncStatusResponse
        with self._status_query_lock:
            response = self._async_channel.request(
                "AsyncStatusQuery",
                self._rmt,
                self._message_id_for_async_request(),
                expected_response="AsyncStatusResponse",
            )
            self._rmt = 0
            return response.control_code

    def async_device_clear(self) -> int:
        """
        perform an AsyncDeviceClear transaction.
        returns the feature_bitmap from the AsyncDeviceClearAcknowledge packet.
        """
        response = self._async_channel.request(
            "AsyncDeviceClear",
            0,
            0,
            expected_response="AsyncDeviceClearAcknowledge",
        )
        return response.control_code

    def device_clear_complete(self, feature_bitmap: int) -> int:
        """
        perform a DeviceClear transaction.
        returns the feature_bitmap from the DeviceClearAcknowledge packet.
        """
        final_feature_bitmap = self._receive_device_clear_ack(wait=False)
        send_msg(self._sync, "DeviceClearComplete", feature_bitmap, 0)
        if final_feature_bitmap is not None:
            return final_feature_bitmap
        final_feature_bitmap = self._receive_device_clear_ack(wait=True)
        if final_feature_bitmap is None:
            raise RuntimeError("no DeviceClearAcknowledge received")
        return final_feature_bitmap

    def _discard_pending_sync_payload(self) -> None:
        """Read and drop the rest of the current payload.

        _payload_remaining is updated as bytes arrive, so an interruption
        (e.g. KeyboardInterrupt) part-way leaves it consistent with the stream.
        """
        if self._payload_remaining > 0:
            buffer = memoryview(bytearray(min(1 << 20, self._payload_remaining)))
            while self._payload_remaining > 0:
                request_size = min(len(buffer), self._payload_remaining)
                data_len = self._sync.recv_into(buffer, request_size)
                if data_len == 0:
                    raise RuntimeError("Connection was dropped by server.")
                self._payload_remaining -= data_len
            self._msg_type = ""

    def _flush_payload(self, payload_length: int) -> None:
        """Discard the payload of a header that was just received."""
        self._payload_remaining = payload_length
        self._discard_pending_sync_payload()

    def _receive_device_clear_ack(self, wait: bool) -> Optional[int]:
        self._discard_pending_sync_payload()
        while True:
            if not wait and not wait_readable([self._sync], 0):
                return None

            response = self._read_header()
            if response.msg_type == "DeviceClearAcknowledge":
                if response.message_parameter != 0 or response.payload_length != 0:
                    raise RuntimeError("invalid DeviceClearAcknowledge message")
                return response.control_code

            if response.msg_type == "FatalError":
                error_message = receive_bounded(self._sync, response.payload_length)
                error = FATALERRORMESSAGE.get(
                    response.control_code,
                    f"device-defined error {response.control_code}",
                )
                raise RuntimeError(f"HiSLIP fatal error {error}: {error_message!r}")

            self._flush_payload(response.payload_length)

    def _begin_message(self) -> None:
        """Bookkeeping before a new message is sent on the sync channel."""
        self._discard_pending_sync_payload()
        if self._response_outstanding:
            # The reply to an earlier message was never fully read, so the
            # server will interrupt it when this message arrives.
            self._stale_interrupt_expected = True

    def _reset_response_tracking(self) -> None:
        self._response_outstanding = False
        self._stale_interrupt_expected = False

    def trigger(self) -> None:
        """send a Trigger packet on the sync channel"""
        self.resync_if_needed()
        self._begin_message()
        send_msg(self._sync, "Trigger", self._rmt, self._message_id)
        self.last_message_id = self._message_id
        self._message_id = (self._message_id + 2) & 0xFFFF_FFFF
        self._response_outstanding = True

    def _send_data_packet(self, payload: BytesBuffer) -> None:
        """send a Data packet on the sync channel"""
        self._begin_message()
        send_msg(self._sync, "Data", self._rmt, self._message_id, payload)
        self.last_message_id = self._message_id
        self._message_id = (self._message_id + 2) & 0xFFFF_FFFF

    def _send_data_end_packet(self, payload: BytesBuffer) -> None:
        """send a DataEnd packet on the sync channel"""
        self._begin_message()
        send_msg(self._sync, "DataEnd", self._rmt, self._message_id, payload)
        self.last_message_id = self._message_id
        self._message_id = (self._message_id + 2) & 0xFFFF_FFFF
        self._response_outstanding = True

    def fatal_error(self, error: str, error_message: str = "") -> None:
        err_msg = (error_message or error).encode()
        send_msg(self._sync, "FatalError", FATALERRORCODE[error], 0, err_msg)

    def error(self, error: str, error_message: str = "") -> None:
        err_msg = (error_message or error).encode()
        send_msg(self._sync, "Error", ERRORCODE[error], 0, err_msg)


# the following two routines are only used for debugging.
# they are commented out to keep them out of normal runs.

# def rxdecode(header):
#     (
#         prologue,
#         msg_type,
#         control_code,
#         message_parameter,
#         payload_length,
#     ) = struct.unpack(HEADER_FORMAT, header)
#
#     msg_type = MESSAGETYPE_STR[msg_type]
#     print(
#         f"Rx: {prologue=}, "
#         f"{msg_type=}, "
#         f"{control_code=}, "
#         f"{message_parameter=}, "
#         f"{payload_length=}"
#     )


# def txdecode(header, payload=b""):
#     (
#         prologue,
#         msg_type,
#         control_code,
#         message_parameter,
#         payload_length,
#     ) = struct.unpack(HEADER_FORMAT, header)
#
#     msg_type = MESSAGETYPE_STR[msg_type]
#     print(
#         f"Tx: {prologue=}, "
#         f"{msg_type=}, "
#         f"{control_code=}, "
#         f"{message_parameter=}, "
#         f"{payload_length=}, "
#         f"{len(payload)=}, "
#         f"{bytes(payload[:20]).decode('iso-8859-1')!r}"
#     )
