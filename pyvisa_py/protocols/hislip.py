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
from typing import Callable, Deque, Dict, Optional, Tuple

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

# VPP-4.3 RULE 3.6.17: access keys are shorter than 256 characters. HiSLIP
# itself does not state a limit for the lock string; the VISA one is applied.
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


class HiSLIPInterruptedError(Exception):
    """Raised when a pending I/O operation is cancelled via terminate().

    This is the pyvisa-py equivalent of NI-VISA's VI_ERROR_ABORT.
    """

    def __init__(self, message_id: int = 0):
        self.message_id = message_id
        super().__init__(f"HiSLIP I/O terminated (message_id={message_id:#x})")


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
        readable, _, _ = select.select([self, self._cancel_r], [], [], timeout)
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
    receive exactly 'recv_len' bytes from 'sock'.
    no explicit timeout is specified, since it is assumed
    that a call to select indicated that data is available.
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
    """
    Server reply to Initialize, with the negotiated session parameters.

    Attributes: overlap (True if the server uses overlapped mode), version
    (protocol version, major in the high byte) and session_id (needed to
    attach the asynchronous channel).
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "InitializeResponse")
        assert self.payload_length == 0
        self.overlap = bool(self.control_code)
        self.version, self.session_id = struct.unpack("!4xHH8x", self.header)


class AsyncInitializeResponse(RxHeader):
    """
    Server reply to AsyncInitialize, confirming the asynchronous channel.

    Attributes: server_capabilities and vendor_id, both as the raw 2 bytes
    the server sent.
    """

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
    """
    Server reply to AsyncMaxMsgSize.

    Attribute: max_msg_size, the largest message payload in bytes that the
    server accepts on the synchronous channel.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncMaxMsgSizeResponse")
        assert self.control_code == 0
        assert self.message_parameter == 0
        assert self.payload_length == 8
        payload = receive_exact(sock, self.payload_length)
        self.max_msg_size = struct.unpack("!Q", payload)[0]


class AsyncDeviceClearAcknowledge(RxHeader):
    """
    Server reply to AsyncDeviceClear: it has started clearing the device.

    Attribute: feature_bitmap, the features the server proposes.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncDeviceClearAcknowledge")
        self.feature_bitmap = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncInterrupted(RxHeader):
    """
    Asynchronous-channel notice that the server discarded a response because
    a new message was sent before the response had been read.

    Attribute: message_id, the MessageID the server reports. Which message it
    identifies differs between instruments.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncInterrupted")
        assert self.control_code == 0
        self.message_id = self.message_parameter
        assert self.payload_length == 0


class AsyncLockInfoResponse(RxHeader):
    """
    Server reply to AsyncLockInfo: the locks held on the instrument.

    Attributes: exclusive_lock (0 if no client holds an exclusive lock, 1 if
    one does) and clients_holding_locks (the number of clients holding a
    lock of either kind).
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncLockInfoResponse")
        self.exclusive_lock = self.control_code  # 0: no lock, 1: lock granted
        self.clients_holding_locks = self.message_parameter
        assert self.payload_length == 0


class AsyncLockResponse(RxHeader):
    """
    Server reply to AsyncLock.

    Attribute: lock_response, one of the LOCKRESPONSE strings ("failure",
    "success", "success shared" or "error").
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncLockResponse")
        self.lock_response = LOCKRESPONSE[self.control_code]
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncRemoteLocalResponse(RxHeader):
    """Server acknowledgement of AsyncRemoteLocalControl; carries no data."""

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncRemoteLocalResponse")
        assert self.control_code == 0
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncServiceRequest(RxHeader):
    """
    Unsolicited notice that the instrument requests service (an SRQ).

    Attribute: server_status, the instrument's status byte at that moment.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncServiceRequest")
        self.server_status = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


class AsyncStatusResponse(RxHeader):
    """
    Server reply to AsyncStatusQuery.

    Attribute: server_status, the instrument's 8-bit status byte.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "AsyncStatusResponse")
        self.server_status = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


@dataclass(frozen=True, slots=True)
class AsyncMessage:
    """One message received on the asynchronous channel, header fields decoded."""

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
        """Stop the reader threads, fail any waiting request and close the socket."""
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
        """
        Start discarding service requests: queued ones are dropped and new
        ones are ignored until end_device_clear(), because a device clear
        invalidates them.
        """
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
        """Resume delivering service requests after a device clear."""
        with self._state_lock:
            self._device_clear_in_progress = False

    def request(
        self,
        msg_type: str,
        control_code: int,
        message_parameter: int,
        payload: bytes = b"",
        expected_response: Optional[str] = None,
    ) -> AsyncMessage:
        """
        Send a message and wait for the server's reply of type
        expected_response (required). Safe to call from several threads.

        Raises socket.timeout if no reply arrives within the socket timeout,
        HiSLIPInterruptedError if the server reports an AsyncInterrupted
        while waiting, and RuntimeError if the channel fails or is closed.
        """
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
                    )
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
    """
    Server reply to DeviceClearComplete on the synchronous channel; it ends
    the device clear.

    Attribute: feature_bitmap, the features both sides will use afterwards.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "DeviceClearAcknowledge")
        self.feature_bitmap = self.control_code
        assert self.message_parameter == 0
        assert self.payload_length == 0


class Interrupted(RxHeader):
    """
    Synchronous-channel notice that the server discarded a response because a
    new message was sent before the response had been read.

    Attribute: message_id, the MessageID the server reports. Which message it
    identifies differs between instruments.
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "Interrupted")
        assert self.control_code == 0
        self.message_id = self.message_parameter
        assert self.payload_length == 0


class Error(RxHeader):
    """
    Non-fatal error reported by the server; the session stays usable.

    Attributes: error_code (a description from ERRORMESSAGE) and
    error_message (the text the server sent).
    """

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "Error")
        self.error_code = ERRORMESSAGE[self.control_code]
        assert self.message_parameter == 0
        self.error_message = receive_exact(sock, self.payload_length)


class FatalError(RxHeader):
    """
    Fatal error reported by the server; the session cannot continue.

    Attributes: error_code (a description from FATALERRORMESSAGE) and
    error_message (the text the server sent).
    """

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
        self._async = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._async.settimeout(connecting)
        self._async.connect((ip_addr, port))
        self._async.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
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
        self._status_query_lock = threading.Lock()

    # ================ #
    # MEMBER FUNCTIONS #
    # ================ #

    def close(self) -> None:
        """Close both channels. The server ends the session when they close."""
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

        # receive data, terminating after len(recv_buffer) bytes or
        # after receiving a DataEnd message.
        #
        # note the use of receive_exact_into (which calls socket.recv_into),
        # avoiding unnecessary copies.
        #
        with self._receive_state_lock:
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
                recv_buffer.extend(b"\x00" * request_size)

                if term_byte is None:
                    # No termination character, just receive the exact number of bytes requested.
                    receive_exact_into(
                        self._sync,
                        memoryview(recv_buffer)[start : start + request_size],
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
                    receive_exact_into(
                        self._sync, memoryview(recv_buffer)[start : start + received]
                    )
                    del recv_buffer[start + received :]
                    self._last_read_termchar = term_index >= 0

                # Update the remaining payload length after receiving data.
                self._payload_remaining -= received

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

            return bytes(recv_buffer)
        finally:
            with self._receive_state_lock:
                self._receiving.clear()

    def _next_data_header(self) -> Tuple[str, int]:
        """
        receive the next data header (either Data or DataEnd), check the
        message_id, and return the msg_type and payload_length.
        """
        while True:
            header = RxHeader(self._sync)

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
                # Server sent Interrupted in response to AsyncDeviceClear.
                # Per IVI-6.1, the client should discard buffered data and
                # signal the abort to the caller.
                raise HiSLIPInterruptedError(header.message_parameter)

            # we're out of sync.  flush this message and continue.
            receive_flush(self._sync, header.payload_length)

        return header.msg_type, header.payload_length

    def device_clear(self) -> None:
        """
        Clear the device: discard pending I/O and resynchronize the session.

        Runs the HiSLIP device clear transaction, which also renegotiates
        the session features, then restarts message numbering, so I/O can
        continue as on a new session.
        """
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
        Open the HiSLIP session on the synchronous channel.

        Offers the protocol version, a vendor id and the sub-address (the
        "hislipN" part of the resource name). The response carries the
        session id needed to attach the asynchronous channel, the protocol
        version the server agreed to, and whether it uses overlapped mode.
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
        Attach the asynchronous channel to the session opened by initialize().

        session_id is the id from the InitializeResponse. The response tells
        which vendor id the server reports and its capability flags.
        """
        send_msg(self._async, "AsyncInitialize", 0, session_id)
        return AsyncInitializeResponse(self._async)

    def async_maximum_message_size(self, size: int) -> int:
        """
        Tell the server the largest message we accept and learn its limit.

        size is the largest message payload, in bytes, we are willing to
        receive. Returns the largest payload the server accepts, which limits
        how much one Data message we send may carry.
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

    def async_lock_status(self) -> tuple[bool, int]:
        """
        Ask the server about the locks currently held on the instrument.

        Returns (exclusive_lock, clients_holding_locks). exclusive_lock is
        True if a client holds an exclusive lock. clients_holding_locks is the
        number of clients that hold a lock of either kind, so with
        exclusive_lock False a non-zero count means shared locks are held.
        Both values describe the whole instrument, not only this session.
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
        return bool(response.control_code), response.message_parameter

    def async_lock_info(self) -> int:
        """
        Ask the server whether any client currently holds an exclusive lock.

        Returns 1 if a client (not necessarily this session) holds an
        exclusive lock on the instrument, otherwise 0. A shared lock does not
        count, so this is 0 while only shared locks are held. Use
        async_lock_status() to also learn how many clients hold a lock.
        """
        return int(self.async_lock_status()[0])

    def async_lock_request(self, timeout_ms: int, lock_string: str = "") -> str:
        """
        Ask the server for a lock on the instrument.

        An empty lock_string requests an exclusive lock. A non-empty one
        requests a shared lock identified by that string, which other
        sessions can join by asking for the same string. timeout_ms is how
        long the server may wait for the lock to become available; 0 means
        grant it only if it is available immediately.

        Returns "success" (the lock was granted, exclusive or shared),
        "failure" (not granted before the timeout) or "error" (a redundant
        request: this session already holds the lock).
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
        Release the lock this session holds.

        Returns "success" if an exclusive lock was released, "success shared"
        if a shared lock was released, or "error" if this session holds no
        lock to release.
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
        Change the instrument's remote/local state (front panel control).

        remotelocalcontrol is a key of REMOTELOCALCONTROLCODE, such as
        "enableRemote" or "justGTL" (go to local). The options mirror the
        GPIB remote-enable, go-to-local and local-lockout operations.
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
        Read the instrument's status byte over the asynchronous channel.

        Works while a response is still being transferred. Returns the 8-bit
        status byte, as viReadSTB() does. Querying it also clears the RQS bit,
        which lets the server send further service requests.

        The request tells the server (the RMT-delivered flag) when we have
        handed a complete response to the caller since the last such report,
        so it can tell whether the MAV bit in the status still describes
        unread data. Each completed response is reported only once.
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
        Start a device clear: ask the server to discard pending I/O.

        This is the first step of the clear. Returns the features the server
        proposes for the session (such as overlapped mode), as a bitmap. The
        caller then finishes the clear with device_clear_complete(), passing
        that bitmap back to accept the server's proposal.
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
        Finish a device clear on the synchronous channel.

        feature_bitmap is the features we ask for, normally the bitmap
        returned by async_device_clear(). Sends DeviceClearComplete and waits
        for the server's DeviceClearAcknowledge, which ends the clear.
        Returns the features that both sides will use from then on.
        """
        final_feature_bitmap = self._receive_device_clear_ack(wait=False)
        send_msg(self._sync, "DeviceClearComplete", feature_bitmap, 0)
        if final_feature_bitmap is not None:
            return final_feature_bitmap
        final_feature_bitmap = self._receive_device_clear_ack(wait=True)
        assert final_feature_bitmap is not None
        return final_feature_bitmap

    def _discard_pending_sync_payload(self) -> None:
        if self._payload_remaining > 0:
            receive_flush(self._sync, self._payload_remaining)
            self._payload_remaining = 0
            self._msg_type = ""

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
        self._discard_pending_sync_payload()
        send_msg(self._sync, "Trigger", self._rmt, self._message_id)
        self.last_message_id = self._message_id
        self._message_id = (self._message_id + 2) & 0xFFFF_FFFF

    def _send_data_packet(self, payload: BytesBuffer) -> None:
        """send a Data packet on the sync channel"""
        self._discard_pending_sync_payload()
        send_msg(self._sync, "Data", self._rmt, self._message_id, payload)
        self.last_message_id = self._message_id
        self._message_id = (self._message_id + 2) & 0xFFFF_FFFF

    def _send_data_end_packet(self, payload: BytesBuffer) -> None:
        """send a DataEnd packet on the sync channel"""
        self._discard_pending_sync_payload()
        send_msg(self._sync, "DataEnd", self._rmt, self._message_id, payload)
        self.last_message_id = self._message_id
        self._message_id = (self._message_id + 2) & 0xFFFF_FFFF

    def fatal_error(self, error: str, error_message: str = "") -> None:
        """
        Send the server a FatalError. error is a key of FATALERRORCODE;
        error_message is optional text, defaulting to the error name.
        """
        err_msg = (error_message or error).encode()
        send_msg(self._sync, "FatalError", FATALERRORCODE[error], 0, err_msg)

    def error(self, error: str, error_message: str = "") -> None:
        """
        Send the server an Error. error is a key of ERRORCODE; error_message
        is optional text, defaulting to the error name.
        """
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
