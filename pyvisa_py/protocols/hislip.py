"""
Python implementation of HiSLIP protocol.  Based on the HiSLIP spec:

http://www.ivifoundation.org/downloads/Class%20Specifications/IVI-6.1_HiSLIP-1.1-2024-02-24.pdf
"""

import queue
import select
import socket
import struct
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, Iterator, Optional, TypeVar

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


class HiSLIPInterruptedError(Exception):
    """Raised when a pending I/O operation is cancelled via terminate().

    This is the pyvisa-py equivalent of NI-VISA's VI_ERROR_ABORT.
    """

    def __init__(self, message_id: int = 0):
        self.message_id = message_id
        super().__init__(f"HiSLIP I/O terminated (message_id={message_id:#x})")


class _RmtInFlight(Exception):
    """A partially sent frame holds RMT; no bytes of the status query were sent."""


_IOResult = TypeVar("_IOResult", bytes, int)


class _ChannelSocket(socket.socket):
    """Connected socket with nonblocking writes and a configurable I/O timeout."""

    def __init__(self, sock: socket.socket) -> None:
        self._io_timeout = sock.gettimeout()
        super().__init__(sock.family, sock.type, sock.proto, fileno=sock.detach())
        super().setblocking(False)

    def settimeout(self, value: Optional[float]) -> None:
        if value is not None and value < 0:
            raise ValueError("Timeout value out of range")
        self._io_timeout = value

    def gettimeout(self) -> Optional[float]:
        return self._io_timeout

    def setblocking(self, flag: bool) -> None:
        self.settimeout(None if flag else 0)

    def getblocking(self) -> bool:
        return self._io_timeout != 0

    def _wait_readable(self, timeout: Optional[float]) -> None:
        if timeout != 0 and not select.select([self], [], [], timeout)[0]:
            raise socket.timeout("timed out")

    def _wait_writable(self, timeout: Optional[float]) -> None:
        if timeout != 0 and not select.select([], [self], [], timeout)[1]:
            raise socket.timeout("timed out")

    def _ready_io(
        self, wait: Callable[[Optional[float]], None], io: Callable[[], _IOResult]
    ) -> _IOResult:
        timeout = self.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            wait(timeout)
            try:
                return io()
            except BlockingIOError:
                if timeout == 0:
                    raise
            # Readiness is advisory; another thread can also consume it.
            if deadline is not None:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise socket.timeout("timed out")

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:
        recv = super().recv_into
        return self._ready_io(self._wait_readable, lambda: recv(buffer, nbytes, flags))

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        recv = super().recv
        if bufsize <= 0:
            return recv(bufsize, flags)
        return self._ready_io(self._wait_readable, lambda: recv(bufsize, flags))

    def write_all(self, size: int, write: Callable[[int], int]) -> None:
        timeout = self.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        offset = 0
        while offset < size:
            try:
                n = write(offset)
            except BlockingIOError:
                if timeout == 0:
                    raise
            else:
                if not n:
                    raise RuntimeError("Connection was dropped by server.")
                offset += n
                if offset == size:
                    return
                if timeout == 0:
                    continue
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise socket.timeout("timed out")
            self._wait_writable(remaining)

    def sendall(self, data, flags: int = 0) -> None:
        with memoryview(data).cast("B") as view:
            self.write_all(
                len(view), lambda offset: self.send_nowait(view[offset:], flags)
            )

    def send_nowait(self, data: BytesBuffer, flags: int = 0) -> int:
        return super().send(data, flags)

    def send(self, data, flags: int = 0) -> int:
        return self._ready_io(
            self._wait_writable, lambda: self.send_nowait(data, flags)
        )


class CancellableSocket(_ChannelSocket):
    """Socket subclass that supports cross-thread cancellation via select().

    Takes ownership of an existing socket's file descriptor and interposes
    a cancel pipe on recv_into().  When cancel() is called from another
    thread, any blocked recv_into() returns immediately with
    HiSLIPInterruptedError.

    This implements the "self-pipe trick" for viTerminate() support.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock)
        self._cancel_r, self._cancel_w = socket.socketpair()
        self._cancel_r.setblocking(False)
        self._cancel_w.setblocking(False)
        self._cancel_enabled = True

    def _wait_cancellable(self, timeout: Optional[float]) -> None:
        if not self._cancel_enabled:
            return super()._wait_readable(timeout)
        readable, _, _ = select.select([self, self._cancel_r], [], [], timeout)
        if not readable:
            raise socket.timeout("timed out")
        if self._cancel_r in readable:
            self.drain_cancel()
            raise HiSLIPInterruptedError(0)

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:
        return self._ready_io(
            self._wait_cancellable,
            lambda: socket.socket.recv_into(self, buffer, nbytes, flags),
        )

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
    """Discard exactly recv_len bytes from the socket."""
    for _ in _discard_chunks(sock, recv_len):
        pass


def _discard_chunks(sock: socket.socket, recv_len: int) -> Iterator[int]:
    """Yield the number of bytes discarded by each successful socket read."""
    recv_buffer = bytearray(min(1 << 20, recv_len))
    while recv_len:
        data_len = sock.recv_into(recv_buffer, min(len(recv_buffer), recv_len))
        if data_len == 0:
            raise RuntimeError("Connection was dropped by server.")
        recv_len -= data_len
        yield data_len


def receive_exact(sock: socket.socket, recv_len: int) -> bytearray:
    """
    receive exactly 'recv_len' bytes from 'sock'.
    no explicit timeout is specified, since it is assumed
    that a call to select indicated that data is available.
    returns a bytearray containing the received data.
    """
    recv_buffer = bytearray(recv_len)
    receive_exact_into(sock, recv_buffer)
    return recv_buffer


def receive_exact_into(sock: socket.socket, recv_buffer: MutableBytesBuffer) -> None:
    """
    receive data from 'sock' to exactly fill 'recv_buffer'.
    no explicit timeout is specified, since it is assumed
    that a call to select indicated that data is available.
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


def send_msg(
    sock: socket.socket,
    msg_type: str,
    control_code: int,
    message_parameter: Optional[int],
    payload: BytesBuffer = b"",
    *,
    write_frame: Optional[Callable[[bytearray], None]] = None,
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
    if write_frame is None:
        sock.sendall(msg)
    else:
        write_frame(msg)


class RxHeader:
    """Generic base class for receiving messages.

    specific protocol responses subclass this class.
    """

    def __init__(
        self,
        sock: socket.socket,
        expected_message_type: Optional[str] = None,
    ) -> None:
        """receive and decode the HiSLIP message header"""
        self.header = receive_exact(sock, HEADER_SIZE)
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
            payload = (
                (": " + str(receive_exact(sock, self.payload_length)))
                if self.payload_length > 0
                else ""
            )
            raise RuntimeError(
                "expected message type '%s', received '%s%s'"
                % (expected_message_type, self.msg_type, payload)
            )

        if self.msg_type == "DataEnd" or self.msg_type == "Data":
            assert self.control_code == 0
            self.message_id = self.message_parameter


class InitializeResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "InitializeResponse")
        assert self.payload_length == 0
        self.overlap = bool(self.control_code)
        self.version, self.session_id = struct.unpack("!4xHH8x", self.header)


class AsyncInitializeResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncInitializeResponse")
        assert self.control_code == 0
        assert self.payload_length == 0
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
        assert self.control_code == 0
        assert self.message_parameter == 0
        assert self.payload_length == 8
        payload = receive_exact(sock, self.payload_length)
        self.max_msg_size = struct.unpack("!Q", payload)[0]


class AsyncDeviceClearAcknowledge(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncDeviceClearAcknowledge")
        self.feature_bitmap = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncInterrupted(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncInterrupted")
        assert self.control_code == 0
        self.message_id = self.message_parameter
        assert self.payload_length == 0


class AsyncLockInfoResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncLockInfoResponse")
        self.exclusive_lock = self.control_code  # 0: no lock, 1: lock granted
        self.clients_holding_locks = self.message_parameter
        assert self.payload_length == 0


class AsyncLockResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncLockResponse")
        self.lock_response = LOCKRESPONSE[self.control_code]
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncRemoteLocalResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncRemoteLocalResponse")
        assert self.control_code == 0
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncServiceRequest(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncServiceRequest")
        self.server_status = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncStatusResponse(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncStatusResponse")
        self.server_status = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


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
        # And start the thread
        if not self._thread.is_alive():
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

    def request(
        self,
        msg_type: str,
        control_code: int,
        message_parameter: int,
        payload: bytes = b"",
        expected_response: Optional[str] = None,
        *,
        write_frame: Optional[Callable[[bytearray], None]] = None,
    ) -> AsyncMessage:
        if expected_response is None:
            raise ValueError("expected_response is required for async requests")

        timeout = self._sock.gettimeout()
        pending = _PendingRequest(expected_response)

        try:
            with self._send_lock:
                with self._state_lock:
                    if self._failure is not None:
                        raise self._failure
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
                        write_frame=write_frame,
                    )
                except _RmtInFlight:
                    with self._state_lock:
                        if not pending.done:
                            self._pending_requests[expected_response].remove(pending)
                    raise
                except Exception:
                    self._fail_pending(
                        lambda: RuntimeError("async channel send failed"),
                        terminal=True,
                    )
                    raise

            deadline = None if timeout is None else time.monotonic() + float(timeout)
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
        finally:
            with self._state_lock:
                if not pending.done:
                    pending.abandoned = True

    def _read_exact(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            if self._stop.is_set():
                raise OSError("async channel stopped")
            readable, _, _ = select.select([self._sock], [], [], 0.5)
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
            for requests in self._pending_requests.values():
                for pending in requests:
                    if not pending.abandoned:
                        pending.error = error_factory()
                        pending.done = True
            self._pending_requests.clear()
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
        assert self.message_parameter == 0
        assert self.payload_length == 0


class Interrupted(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "Interrupted")
        assert self.control_code == 0
        self.message_id = self.message_parameter
        assert self.payload_length == 0


class Error(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "Error")
        self.error_code = ERRORMESSAGE[self.control_code]
        assert self.message_parameter == 0
        self.error_message = receive_exact(sock, self.payload_length)


class FatalError(RxHeader):
    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "FatalError")
        self.error_code = FATALERRORMESSAGE[self.control_code]
        assert self.message_parameter == 0
        self.error_message = receive_exact(sock, self.payload_length)


class Instrument:
    """
    this is the principal export from this module.  it opens up a HiSLIP
    connection to the instrument at the specified IP address.
    """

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

        # open the synchronous socket and send an initialize packet
        raw_sync = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw_sync.settimeout(connecting)
        raw_sync.connect((ip_addr, port))
        raw_sync.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        # Wrap with CancellableSocket for viTerminate() support.
        # The wrapper interposes select() on recv_into() so that a cancel()
        # call from another thread can unblock a pending read.
        self._sync: CancellableSocket = CancellableSocket(raw_sync)

        init = self.initialize(sub_address=sub_address.encode("ascii"))
        if init.overlap != 0:
            print("**** prefer overlap = %d" % init.overlap)
        # We set the user timeout once we managed to initialize the connection.
        self._sync.settimeout(timeout)

        # open the asynchronous socket and send an initialize packet
        raw_async = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw_async.settimeout(connecting)
        raw_async.connect((ip_addr, port))
        raw_async.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._async = _ChannelSocket(raw_async)
        self._async_init = self.async_initialize(session_id=init.session_id)
        # We set the user timeout once we managed to initialize the connection.
        self._async.settimeout(timeout)

        self._async_channel = AsyncChannel(
            self._async,
            event_callback=event_callback,
            interrupt_callback=interrupt_callback,
        )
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
        self._transaction_lock = threading.Condition()
        self._rmt_in_flight = False
        self._sync_send_lock = threading.Lock()
        self._read_invalidated = False
        self._status_query_lock = threading.Lock()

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
        """Invalidate the previous response after a successful send or reset."""
        self._last_message_id = message_id
        # After a send, the unread tail is stale but still on the wire.
        # Keep its length so the next read can skip to the next header.
        if message_id is None:
            self._rmt = 0
            self._payload_remaining = 0
            self._last_read_rmt = False
            self._last_read_termchar = False
        self._msg_type = ""
        self._read_invalidated = True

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
        data_view = memoryview(data)
        num_bytes_to_send = len(data)
        max_payload_size = self._max_msg_size - HEADER_SIZE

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

        return len(data)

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

        with self._receive_state_lock:
            self._receiving.set()
        try:
            recv_buffer = bytearray()
            term_byte = (
                bytes((termination_char,)) if termination_char is not None else None
            )
            saw_end = False
            with self._transaction_lock:
                self._last_read_rmt = self._last_read_termchar = False
                self._read_invalidated = False
            if max_len <= 0:
                return b""

            while True:
                if not self._payload_remaining:
                    self._next_data_header()
                with self._transaction_lock:
                    discard = not self._msg_type
                    if discard or self._read_invalidated:
                        recv_buffer.clear()
                        saw_end = False
                        self._read_invalidated = False
                if discard:
                    self._discard_pending_sync_payload()
                    continue

                termchar = self._read_payload(recv_buffer, max_len, term_byte)
                with self._transaction_lock:
                    # A send may have invalidated these bytes during the socket read.
                    if self._read_invalidated:
                        continue
                    end = not self._payload_remaining and self._msg_type == "DataEnd"
                    if end:
                        saw_end = True
                        self._msg_type = ""
                    if (
                        termchar
                        or (end and not suppress_end)
                        or len(recv_buffer) == max_len
                    ):
                        self._last_read_rmt = saw_end
                        self._last_read_termchar = termchar
                        if saw_end:
                            self._rmt = 1
                        return bytes(recv_buffer)
        finally:
            with self._receive_state_lock:
                self._receiving.clear()

    def _read_payload(
        self, buffer: bytearray, max_len: int, term_byte: Optional[bytes]
    ) -> bool:
        """Append payload bytes, stopping at an enabled terminator."""
        start = len(buffer)
        size = min(self._payload_remaining, max_len - start)
        if not size:
            return False
        buffer.extend(b"\x00" * size)
        term_index = -1
        with memoryview(buffer)[start:] as view:
            if term_byte is not None:
                peeked = self._sync.recv_into(view, size, socket.MSG_PEEK)
                if not peeked:
                    raise RuntimeError("Connection was dropped by server.")
                term_index = buffer.find(term_byte, start, start + peeked)
                size = term_index - start + 1 if term_index >= 0 else peeked
            received = 0
            while received < size:
                n = self._sync.recv_into(view[received:size], size - received)
                if not n:
                    raise RuntimeError("Connection was dropped by server.")
                received += n
                self._payload_remaining -= n
        del buffer[start + size :]
        return term_index >= 0

    def _next_data_header(self) -> None:
        """Record the next payload length and validate its ID against the latest send."""
        while True:
            header = RxHeader(self._sync)

            if header.msg_type in ("Data", "DataEnd"):
                with self._transaction_lock:
                    self._payload_remaining = header.payload_length
                    wildcard = (
                        header.msg_type == "Data"
                        and header.message_parameter == 0xFFFF_FFFF
                    )
                    self._msg_type = (
                        header.msg_type
                        if wildcard or header.message_parameter == self.last_message_id
                        else ""
                    )
                return

            if header.msg_type == "Interrupted":
                # Server sent Interrupted in response to AsyncDeviceClear.
                # Per IVI-6.1, the client should discard buffered data and
                # signal the abort to the caller.
                raise HiSLIPInterruptedError(header.message_parameter)

            # we're out of sync.  flush this message and continue.
            receive_flush(self._sync, header.payload_length)

    def device_clear(self) -> None:
        self._perform_device_clear()
        # reset messageID and resume normal opreation
        self._message_id = 0xFFFF_FF00
        self.last_message_id = None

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
        # 1. Drain the cancel pipe
        self._sync.drain_cancel()

        # Disable cancellation for all cleanup I/O — we don't want the
        # cancel pipe interfering with the device-clear handshake.
        self._sync._cancel_enabled = False
        try:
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
            self._payload_remaining = 0
            self._msg_type = ""

            # 3. Full device clear: AsyncDeviceClear → Interrupted →
            #    DeviceClearComplete → DeviceClearAcknowledge
            self._async_channel.begin_device_clear()
            try:
                feature = self.async_device_clear()
                # Read from the sync channel until we get the Interrupted
                # message. The server sends it after acknowledging the clear.
                saved_timeout = self._sync.gettimeout()
                self._sync.settimeout(2.0)
                try:
                    while True:
                        header = RxHeader(self._sync)
                        if header.msg_type == "Interrupted":
                            break
                        if header.payload_length > 0:
                            receive_flush(self._sync, header.payload_length)
                except socket.timeout:
                    # DeviceClearComplete still resets the protocol if the
                    # server does not send Interrupted.
                    pass
                finally:
                    self._sync.settimeout(saved_timeout)

                self._feature_bitmap = self.device_clear_complete(feature)
            finally:
                self._async_channel.end_device_clear()
        finally:
            self._sync._cancel_enabled = True

        # 4. Reset all protocol state
        self._message_id = 0xFFFF_FF00
        self.last_message_id = None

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
        assert len(response.payload) == 8
        return struct.unpack("!Q", response.payload)[0]

    def async_lock_info(self) -> int:
        """
        perform an AsyncLockInfo transaction.
        returns the exclusive_lock from the AsyncLockInfoResponse packet.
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
        # TODO if you want to support shared locks, you may need to
        # interpret `clients_holding_locks `
        return response.control_code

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
        return LOCKRESPONSE[response.control_code]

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
        return LOCKRESPONSE[response.control_code]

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
            timeout = self._async.gettimeout()
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                try:
                    response = self._async_channel.request(
                        "AsyncStatusQuery",
                        0,
                        0,
                        expected_response="AsyncStatusResponse",
                        write_frame=lambda frame: self._write_flagged_frame(
                            self._async, frame, None
                        ),
                    )
                except _RmtInFlight:
                    # Do not tie up the async dispatcher (e.g. device clear)
                    # while the synchronous channel owns the delivery flag.
                    with self._transaction_lock:
                        self._wait_for_rmt(deadline)
                else:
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
        assert final_feature_bitmap is not None
        return final_feature_bitmap

    def _discard_pending_sync_payload(self) -> None:
        if not self._payload_remaining:
            return
        self._msg_type = ""
        for size in _discard_chunks(self._sync, self._payload_remaining):
            self._payload_remaining -= size

    def _receive_device_clear_ack(self, wait: bool) -> Optional[int]:
        self._discard_pending_sync_payload()
        while True:
            if not wait and not select.select([self._sync], [], [], 0)[0]:
                return None

            response = RxHeader(self._sync)
            if response.msg_type == "DeviceClearAcknowledge":
                if response.message_parameter != 0 or response.payload_length != 0:
                    raise RuntimeError("invalid DeviceClearAcknowledge message")
                return response.control_code

            if response.msg_type == "FatalError":
                error_message = receive_exact(self._sync, response.payload_length)
                error = FATALERRORMESSAGE.get(
                    response.control_code,
                    f"device-defined error {response.control_code}",
                )
                raise RuntimeError(f"HiSLIP fatal error {error}: {error_message!r}")

            if response.payload_length > 0:
                receive_flush(self._sync, response.payload_length)

    def trigger(self) -> None:
        """send a Trigger packet on the sync channel"""
        self._send_transaction("Trigger")

    def _send_data_packet(self, payload: BytesBuffer) -> None:
        """send a Data packet on the sync channel"""
        self._send_transaction("Data", payload)

    def _send_data_end_packet(self, payload: BytesBuffer) -> None:
        """send a DataEnd packet on the sync channel"""
        self._send_transaction("DataEnd", payload)

    def _send_transaction(self, msg_type: str, payload: BytesBuffer = b"") -> None:
        with self._sync_send_lock:
            message_id = self._message_id
            send_msg(
                self._sync,
                msg_type,
                0,
                message_id,
                payload,
                write_frame=lambda frame: self._write_flagged_frame(
                    self._sync, frame, message_id
                ),
            )

    def _write_flagged_frame(
        self, sock: _ChannelSocket, frame: bytearray, message_id: Optional[int]
    ) -> None:
        """Claim RMT when transmission starts; publish the ID on the final byte."""
        view = memoryview(frame)
        timeout = sock.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        owns_rmt = False

        def write(offset: int) -> int:
            nonlocal owns_rmt
            with self._transaction_lock:
                if offset == 0:
                    if self._rmt_in_flight:
                        if message_id is None:
                            raise _RmtInFlight()
                        self._wait_for_rmt(deadline)
                    frame[3] = self._rmt
                    if message_id is None:  # AsyncStatusQuery
                        struct.pack_into(
                            "!I", frame, 4, self._message_id_for_async_request()
                        )
                # Only this nonblocking syscall and its state changes are atomic.
                # Waiting for socket space must not hold up reads or the other channel.
                n = sock.send_nowait(view[offset:])
                if offset == 0 and n and frame[3]:
                    owns_rmt = self._rmt_in_flight = True
                    self._rmt = 0
                if offset + n == len(frame):
                    if message_id is not None:
                        self.last_message_id = message_id
                        self._message_id = (message_id + 2) & 0xFFFF_FFFF
                    if owns_rmt:
                        owns_rmt = self._rmt_in_flight = False
                        self._transaction_lock.notify_all()
                return n

        try:
            sock.write_all(len(frame), write)
        finally:
            if owns_rmt:
                with self._transaction_lock:
                    self._rmt = 1
                    self._rmt_in_flight = False
                    self._transaction_lock.notify_all()

    def _wait_for_rmt(self, deadline: Optional[float]) -> None:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._transaction_lock.wait_for(
            lambda: not self._rmt_in_flight, remaining
        ):
            raise socket.timeout("timed out waiting for HiSLIP RMT delivery")

    def fatal_error(self, error: str, error_message: str = "") -> None:
        err_msg = (error_message or error).encode()
        send_msg(self._sync, "FatalError", FATALERRORCODE[error], 0, err_msg)

    def error(self, error: str, error_message: str = "") -> None:
        err_msg = (error_message or error).encode()
        send_msg(self._sync, "Error", ERRORCODE[error], 0, err_msg)


# the following two routines are only used for debugging.
# they are commented out because their f-strings use a feature
# that is a syntax error in Python versions < 3.7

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
