"""
Implements the interface and instrument classes for Prologix-style devices.

:copyright: 2025 by PyVISA-py Authors, see AUTHORS for more details.
:license: MIT, see LICENSE for more details.

"""

import select
import socket
import sys
import threading
from typing import Any

from pyvisa import attributes, constants, errors, logger, rname
from pyvisa.constants import BufferOperation, ResourceAttribute, StatusCode

from .sessions import Session, UnknownAttribute, VISARMSession
from .tcpip import TCPIPSocketSession

# Allow to work even in the absence of pyserial
try:
    import serial as pyserial
except Exception as e:
    SerialSession = None
    comports = None
    pyserial = None
    ERR_MSG = f"{e}"
else:
    from .serial import SerialSession, comports  # type: ignore

    ERR_MSG = ""

IS_WIN = sys.platform == "win32"


class _PrologixIntfcSession(Session):  # pylint: disable=W0223
    """
    This is the common class for both
    PRLGX-TCPIP<n>::INTFC resources and
    PRLGX-ASRL<n>::INTFC resources.
    """

    # class var for looking up Prologix INTFC instances from board number
    boards: dict = {}

    # Override parsed to take into account the fact that this
    # class is only used for specific kinds of resources
    parsed: rname.TCPIPSocket | rname.PrlgxASRLIntfc
    plus_plus_read: bool = True
    rd_ahead: bytes = b""

    def __init__(
        self,
        resource_manager_session: VISARMSession,
        resource_name: str,
        parsed: rname.ResourceName | None = None,
        access_mode: constants.AccessModes = constants.AccessModes.no_lock,
        open_timeout: int | None = None,
    ) -> None:
        super().__init__(
            resource_manager_session, resource_name, parsed, access_mode, open_timeout
        )

        # store this instance in the dictionary of Prologix interfaces
        self.boards[self.parsed.board] = self

        self.set_attribute(ResourceAttribute.termchar, ord("\n"))
        self.set_attribute(ResourceAttribute.termchar_enabled, True)

        # Set mode as CONTROLLER
        self.write_oob(b"++mode 1\n")

        # Turn off read-after-write to avoid "Query Unterminated" errors
        self.write_oob(b"++auto 0\n")

        # Read timeout is 50ms (from Willow Garage, Inc code)
        self.write_oob(b"++read_tmo_ms 50\n")

        # Do not append CR or LF to GPIB data
        self.write_oob(b"++eos 3\n")

        # Assert EOI with last byte to indicate end of data
        self.write_oob(b"++eoi 1\n")

        # do not append eot_char to recvd data when EOI detected
        self.write_oob(b"++eot_enable 0\n")

        self._gpib_addr = ""

        self.intfc_lock = threading.Lock()

    def close(self) -> StatusCode:
        try:
            _PrologixIntfcSession.boards.pop(self.parsed.board)
        except KeyError:
            # probably raised an exception before __init__ finished
            pass

        return super().close()  # type: ignore[safe-super]

    @property
    def gpib_addr(self) -> str:
        """
        gpib_addr is the currently addressed gpib instrument
        """
        return self._gpib_addr

    @gpib_addr.setter
    def gpib_addr(self, addr: str) -> None:
        if self._gpib_addr != addr:
            self.write_oob(f"++addr {addr}\n".encode())
            self._gpib_addr = addr

    def write_oob(self, data: bytes) -> tuple[int, StatusCode]:
        """out-of-band write (for sending "++" commands)"""
        if self.interface is None:
            raise errors.InvalidSession()

        return super().write(data)

    def read(self, count: int) -> tuple[bytes, StatusCode]:
        if self.interface is None:
            raise errors.InvalidSession()

        if self.plus_plus_read:
            self.plus_plus_read = False
            self.write_oob(b"++read eoi\n")

        return super().read(count)

    def assert_trigger(self, protocol: constants.TriggerProtocol) -> StatusCode:
        """Asserts hardware trigger.

        Implemented by instr sessions, not intfc sessions.
        """
        if self.interface is None:
            raise errors.InvalidSession()

        raise NotImplementedError


@Session.register(constants.InterfaceType.prlgx_tcpip, "INTFC")
class PrologixTCPIPIntfcSession(_PrologixIntfcSession, TCPIPSocketSession):
    """Instantiated for PRLGX-TCPIP<n>::INTFC resources."""

    # Override parsed to take into account the fact that this class is only
    # used for specific kinds of resources
    parsed: rname.TCPIPSocket

    @staticmethod
    def list_resources(wait_time=1.0) -> list[str]:
        # There is no known fast method of distinguishing Prologix TCPIP interfaces
        # from other TCPIP devices, so we return an empty list.
        # If I do not define this method, the base class will call
        # TCPIPSocketSession.list_resources(), which would create duplicates
        # of all TCPIP::SOCKET resources, which is not what we want.
        return []

    def write(self, data: bytes) -> tuple[int, StatusCode]:
        """Writes data to device or interface synchronously.

        Corresponds to viWrite function of the VISA library.

        Parameters
        ----------
        data : bytes
            Data to be written.

        Returns
        -------
        int
            Number of bytes actually transferred
        StatusCode
            Return value of the library call.

        """
        if self.interface is None:
            raise errors.InvalidSession()

        try:
            # use select to wait for write ready
            rd, _wr, _ = select.select([self.interface], [self.interface], [])
            if rd:
                # any data that hasn't been read yet is now considered stale,
                # and should be discarded.
                self.clear()
        except socket.timeout:
            return 0, StatusCode.error_io

        self._pending_buffer.clear()  # discard any stale unread data
        self.plus_plus_read = True
        return super().write(data)


if SerialSession is not None:
    # Mypy is unhappy with the handling of the possibly failing import

    @Session.register(constants.InterfaceType.prlgx_asrl, "INTFC")
    class PrologixASRLIntfcSession(_PrologixIntfcSession, SerialSession):  # type: ignore
        """Instantiated for PRLGX-ASRL<n>::INTFC resources."""

        # Override parsed to take into account the fact that this class is only
        # used for specific kinds of resources
        parsed: rname.PrlgxASRLIntfc  # type: ignore[assignment]

        @staticmethod
        def list_resources() -> list[str]:
            return [
                f"PRLGX-ASRL::{port[0][3:] if IS_WIN else port[0]}::INTFC"
                for port in comports()
            ]

        def after_parsing(self) -> None:
            self.interface = pyserial.serial_for_url(
                ("COM" if IS_WIN else "") + self.parsed.serial_device,
                timeout=self.timeout,
                write_timeout=self.timeout,
                baudrate=115200,
            )

            for name in (
                "ASRL_END_IN",
                "ASRL_END_OUT",
                "SEND_END_EN",
                "TERMCHAR",
                "TERMCHAR_EN",
                "SUPPRESS_END_EN",
                "RSRC_LOCK_STATE",
            ):
                attribute = getattr(constants, "VI_ATTR_" + name)
                self.attrs[attribute] = attributes.AttributesByID[attribute].default

        def write(self, data: bytes) -> tuple[int, StatusCode]:
            """Writes data to device or interface synchronously.

            Corresponds to viWrite function of the VISA library.

            Parameters
            ----------
            data : bytes
                Data to be written.

            Returns
            -------
            int
                Number of bytes actually transferred
            StatusCode
                Return value of the library call.

            """
            if self.interface is None:
                raise errors.InvalidSession()

            if self.interface.inWaiting() > 0:
                # any data that hasn't been read yet is now considered stale,
                # and should be discarded.
                self.interface.flushInput()
            self.plus_plus_read = True
            return super().write(data)
else:
    Session.register_unavailable(
        constants.InterfaceType.prlgx_asrl,
        "INTFC",
        "Please install PySerial (>=3.0) to use this resource type.\n%s" % ERR_MSG,
    )


class PrologixInstrSession(Session):
    """
    This class is instantiated for GPIB<n>::INSTR resources, but only when
    the corresponding PRLGX-xxx<n>::INTFC resource has been instantiated.
    """

    # we don't decorate this class with Session.register() because we don't
    # want it to be registered in the _session_classes array, but we still
    # need to define session_type to make the set_attribute machinery work.
    session_type = (constants.InterfaceType.gpib, "INSTR")

    # Override parsed to take into account the fact that this
    # class is only used for a specific kind of resource
    parsed: rname.GPIBInstr

    @staticmethod
    def list_resources() -> list[str]:
        # TODO: is there a way to get this?
        return []

    def after_parsing(self) -> None:
        self.interface = _PrologixIntfcSession.boards[self.parsed.board]

        self.gpib_addr = self.parsed.primary_address
        if self.parsed.secondary_address:
            # Secondary address of the device to connect to
            # Reference for the GPIB secondary address
            # https://www.mathworks.com/help/instrument/secondaryaddress.html
            # NOTE: a secondary address of 0 is not the same as no secondary address.
            self.gpib_addr += " " + self.parsed.secondary_address

    def close(self) -> StatusCode:
        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        self.interface = None
        return StatusCode.success

    def read(self, count: int) -> tuple[bytes, StatusCode]:
        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        with self.interface.intfc_lock:
            self.interface.gpib_addr = self.gpib_addr
            return self.interface.read(count)

    def write(self, data: bytes) -> tuple[int, StatusCode]:
        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        if not data:
            # Nothing to send: do not touch the interface, whose write
            # would discard pending read data and re-arm "++read".
            return 0, StatusCode.success

        # if the calling function has appended a newline to the data,
        # we don't want it to be escaped.  remove it from the data
        # and stash it away so we can append it after all the escapes
        # have been added in.
        if data[-2:] == b"\r\n":
            last_byte = b"\r\n"
            data = data[:-2]
        elif data[-2:] == b"\n\r":
            last_byte = b"\n\r"
            data = data[:-2]
        elif data[-1] == ord("\n"):
            last_byte = b"\n"
            data = data[:-1]
        else:
            last_byte = b""

        # How many wire bytes each byte of the caller's buffer becomes:
        # escaped characters take two, everything else (including the
        # stashed terminator) takes one.  This lets the interface's
        # wire-byte count be reported back in caller bytes below.
        wire_lengths = [2 if byte in b"\033\n\r+" else 1 for byte in data]
        wire_lengths += [1] * len(last_byte)

        # escape the "special" characters
        data = data.replace(b"\033", b"\033\033")
        data = data.replace(b"\n", b"\033\n")
        data = data.replace(b"\r", b"\033\r")
        data = data.replace(b"+", b"\033+")

        payload = data + last_byte
        with self.interface.intfc_lock:
            self.interface.gpib_addr = self.gpib_addr
            # Write the whole payload, like the TCP (sendall) and serial
            # (blocking) interface writes do: stopping inside an escape
            # sequence would leave a dangling escape byte on the wire
            # that a caller retrying the unreported bytes would corrupt.
            written = 0
            status = StatusCode.success
            while written < len(payload):
                count, status = self.interface.write(payload[written:])
                if count <= 0:
                    if status == StatusCode.success:
                        # No progress on an incomplete payload is not a
                        # successful write, whatever the interface said.
                        status = StatusCode.error_io
                    break
                written += count
                if status != StatusCode.success:
                    break

        # Only count caller bytes whose wire bytes were fully written;
        # a partial write stopping inside an escape sequence does not
        # count the byte being escaped.
        count = 0
        for wire_length in wire_lengths:
            if written < wire_length:
                break
            written -= wire_length
            count += 1
        return count, status

    def flush(self, mask: BufferOperation) -> StatusCode:
        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        return self.interface.flush(mask)

    def clear(self) -> StatusCode:
        """Clears a device.

        Corresponds to viClear function of the VISA library.

        Returns
        -------
        StatusCode
            Return value of the library call.

        """
        logger.debug("GPIB.device clear")
        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        with self.interface.intfc_lock:
            self.interface.gpib_addr = self.gpib_addr
            _, status_code = self.interface.write_oob(b"++clr\n")

        return status_code

    def assert_trigger(self, protocol: constants.TriggerProtocol) -> StatusCode:
        """Asserts hardware trigger.

        Parameters
        ----------
        protocol : constants.TriggerProtocol
            Triggering protocol to use.
            Only supports constants.TriggerProtocol.default

        Returns
        -------
        StatusCode
            Return value of the library call.

        """
        logger.debug("GPIB.device assert hardware trigger")

        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        with self.interface.intfc_lock:
            self.interface.gpib_addr = self.gpib_addr
            _, status_code = self.interface.write_oob(b"++trg\n")

        return status_code

    def read_stb(self) -> tuple[int, StatusCode]:
        """Read the device status byte."""
        if self.interface is None or self.interface.interface is None:
            raise errors.InvalidSession()

        with self.interface.intfc_lock:
            self.interface.gpib_addr = self.gpib_addr
            self.interface.write_oob(b"++spoll\n")
            data, status_code = self.interface.read(32)

        return (int(data), status_code)

    def _get_attribute(self, attribute: ResourceAttribute) -> tuple[Any, StatusCode]:
        """Get the value for a given VISA attribute for this session.

        Use to implement custom logic for attributes.

        Parameters
        ----------
        attribute : ResourceAttribute
            Attribute for which the state query is made

        Returns
        -------
        Any
            State of the queried attribute for a specified resource
        StatusCode
            Return value of the library call.

        """
        raise UnknownAttribute(attribute)

    def _set_attribute(
        self, attribute: ResourceAttribute, attribute_state: Any
    ) -> StatusCode:
        """Sets the state of an attribute.

        Corresponds to viSetAttribute function of the VISA library.

        Parameters
        ----------
        attribute : constants.ResourceAttribute
            Attribute for which the state is to be modified. (Attributes.*)
        attribute_state : Any
            The state of the attribute to be set for the specified object.

        Returns
        -------
        StatusCode
            Return value of the library call.

        """
        raise UnknownAttribute(attribute)
