"""Test USB opening errors without communicating with an instrument."""

import errno
from contextlib import closing
from types import SimpleNamespace

import pytest

import pyvisa
from pyvisa.constants import (
    VI_TMO_INFINITE,
    InterfaceType,
    ResourceAttribute,
    StatusCode,
)
from pyvisa_py.sessions import Session

usb = pytest.importorskip("usb")
pytestmark = pytest.mark.skipif(
    (InterfaceType.usb, "INSTR") not in dict(Session.iter_valid_session_classes()),
    reason="PyUSB and a usable backend are required",
)


@pytest.mark.parametrize("error_number", [errno.EBUSY, errno.EIO])
def test_usb_open_error(monkeypatch, error_number):
    error = usb.core.USBError("USB interface unavailable", errno=error_number)
    session_class = Session.get_session_class(InterfaceType.usb, "INSTR")

    def fail_open(*args):
        raise error

    monkeypatch.setattr(session_class, "_intf_cls", fail_open)
    with closing(pyvisa.ResourceManager("@py")) as resource_manager:
        sessions_before = set(resource_manager.visalib.sessions)
        expected = (
            pyvisa.VisaIOError if error_number == errno.EBUSY else usb.core.USBError
        )

        with pytest.raises(expected) as exc:
            resource_manager.open_resource("USB0::0x1234::0x5678::TEST::INSTR")

        if error_number == errno.EBUSY:
            assert exc.value.error_code == StatusCode.error_resource_busy
        else:
            assert exc.value is error
        assert set(resource_manager.visalib.sessions) == sessions_before


@pytest.mark.parametrize("error_number", [errno.EBUSY, errno.EIO])
def test_usb_set_configuration_error(monkeypatch, error_number):
    """A failed set_configuration reaches the session as the original USBError."""
    from pyvisa_py.protocols import usbtmc

    error = usb.core.USBError("Cannot set configuration", errno=error_number)

    class UnconfiguredDevice:
        def is_kernel_driver_active(self, interface):
            return False

        def get_active_configuration(self):
            raise usb.core.USBError("Configuration not set")

        def set_configuration(self):
            raise error

    monkeypatch.setattr(
        usbtmc.USBTMC,
        "find_devices",
        staticmethod(lambda *a, **k: [UnconfiguredDevice()]),
    )
    with closing(pyvisa.ResourceManager("@py")) as resource_manager:
        expected = (
            pyvisa.VisaIOError if error_number == errno.EBUSY else usb.core.USBError
        )

        with pytest.raises(expected) as exc:
            resource_manager.open_resource("USB0::0x1234::0x5678::TEST::INSTR")

        if error_number == errno.EBUSY:
            assert exc.value.error_code == StatusCode.error_resource_busy
        else:
            assert exc.value is error


@pytest.mark.parametrize("resource_class", ["INSTR", "RAW"])
@pytest.mark.parametrize(
    "open_kwargs, expected_timeout",
    [({}, 2000), ({"timeout": 125}, 125), ({"timeout": None}, VI_TMO_INFINITE)],
)
def test_usb_open_timeout(monkeypatch, resource_class, open_kwargs, expected_timeout):
    """Opening USB resources preserves the default or explicitly requested timeout."""
    interface = SimpleNamespace(timeout=999, close=lambda: None)
    session_class = Session.get_session_class(InterfaceType.usb, resource_class)
    monkeypatch.setattr(session_class, "_intf_cls", lambda *args: interface)

    with closing(pyvisa.ResourceManager("@py")) as resource_manager:
        with resource_manager.open_resource(
            f"USB0::0x1234::0x5678::TEST::{resource_class}", **open_kwargs
        ) as resource:
            assert (
                resource.get_visa_attribute(ResourceAttribute.timeout_value)
                == expected_timeout
            )
            assert interface.timeout == expected_timeout


def test_usb_raw_read(monkeypatch):
    """USB RAW reads go through USBRawDevice.read to the Bulk-IN endpoint."""
    from pyvisa_py.protocols.usbraw import USBRawDevice

    reads = []

    def endpoint_read(size, timeout):
        reads.append(size)
        return memoryview(b"abc")

    interface = object.__new__(USBRawDevice)
    interface.usb_recv_ep = SimpleNamespace(read=endpoint_read)
    interface.close = lambda: None
    session_class = Session.get_session_class(InterfaceType.usb, "RAW")
    monkeypatch.setattr(session_class, "_intf_cls", lambda *args: interface)

    with closing(pyvisa.ResourceManager("@py")) as resource_manager:
        with resource_manager.open_resource(
            "USB0::0x1234::0x5678::TEST::RAW"
        ) as resource:
            assert resource.read_bytes(6) == b"abcabc"

    assert reads == [USBRawDevice.RECV_CHUNK] * 2
