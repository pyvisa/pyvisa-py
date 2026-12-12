"""Tests for pass_control, CIC state, TERMCHAR_EN and opening a missing board.

:copyright: 2014-2024 by PyVISA-py Authors, see AUTHORS for more details.
:license: MIT, see LICENSE for more details.

"""

import types

import pytest

from pyvisa import constants
from pyvisa.constants import ResourceAttribute, StatusCode
from pyvisa.rname import parse_resource_name
from pyvisa_py.sessions import OpenError, Session

from .fake_gpib import FakeBus, FakeGpibError, import_gpib_session_module

CIC = 0x0020
CMPL = 0x0100
REOS = 0x0400


@pytest.fixture
def module(monkeypatch):
    bus = FakeBus()
    module = import_gpib_session_module(monkeypatch, bus)
    return module


def fake_session(module, resource_name="GPIB0::INTFC", **attrs):
    session = types.SimpleNamespace(parsed=parse_resource_name(resource_name))
    session.__dict__.update(attrs)
    return session


class StatusGpib:
    """Board handle whose ibsta() only changes when wait() is called."""

    def __init__(self, current, last):
        self.current, self.last = current, last
        self.waited = []

    def wait(self, mask):
        self.waited.append(mask)
        self.last = self.current

    def ibsta(self):
        return self.last


@pytest.mark.parametrize(
    "current, expected", [(CIC | CMPL, constants.VI_TRUE), (CMPL, constants.VI_FALSE)]
)
def test_cic_state_is_read_from_the_board(module, current, expected):
    # the last call returned a status without CIC, the board is CIC now
    ifc = StatusGpib(current=current, last=CMPL if current & CIC else CIC)
    session = fake_session(module, controller=ifc)
    value, status = module.GPIBInterface._get_attribute(
        session, constants.VI_ATTR_GPIB_CIC_STATE
    )
    assert (value, status) == (expected, StatusCode.success)
    assert ifc.waited == [0]


@pytest.mark.parametrize(
    "raw, expected", [(REOS, constants.VI_TRUE), (0, constants.VI_FALSE)]
)
def test_termchar_enabled_is_a_boolean(module, raw, expected):
    ifc = types.SimpleNamespace(ask=lambda option: raw)
    session = fake_session(module, "GPIB0::6::INSTR", interface=ifc, controller=ifc)
    value, status = module._GPIBCommon._get_attribute(
        session, ResourceAttribute.termchar_enabled
    )
    assert (value, status) == (expected, StatusCode.success)


@pytest.mark.parametrize(
    "sad, expected_sad", [(constants.VI_NO_SEC_ADDR, 0), (0, 0x60), (5, 0x65)]
)
@pytest.mark.parametrize("close_fails", [False, True])
def test_pass_control(module, monkeypatch, sad, expected_sad, close_fails):
    calls = []

    def dev(board, pad, sad):
        calls.append(("dev", board, pad, sad))
        return 42

    def close(handle):
        calls.append(("close", handle))
        if close_fails:
            raise FakeGpibError("close() error: Iberr 1, not CIC")

    monkeypatch.setattr(module.gpib, "dev", dev, raising=False)
    monkeypatch.setattr(module.gpib, "close", close, raising=False)

    def ibpct(handle):
        calls.append(("ibpct", handle))
        return CMPL

    monkeypatch.setattr(module, "gpib_lib", types.SimpleNamespace(ibpct=ibpct))
    session = fake_session(module)
    status = module.GPIBInterface.gpib_pass_control(session, 6, sad)
    assert status == StatusCode.success
    assert calls == [("dev", 0, 6, expected_sad), ("ibpct", 42), ("close", 42)]


def test_missing_board_is_an_open_error(module, monkeypatch):
    class MissingBoard:
        def __init__(self, *args, **kwargs):
            raise FakeGpibError("dev() error: Errno 2, No such file or directory")

    monkeypatch.setattr(module, "Gpib", MissingBoard)
    cls = Session._session_classes[(constants.InterfaceType.gpib, "INSTR")]
    with pytest.raises(OpenError) as exc:
        cls(1, "GPIB1::6::INSTR", parse_resource_name("GPIB1::6::INSTR"))
    assert exc.value.error_code == StatusCode.error_resource_not_found
