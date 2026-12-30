# -*- coding: utf-8 -*-
"""Test Prologix instrument writes against a fake interface session.

:copyright: 2014-2024 by PyVISA-py Authors, see AUTHORS for more details.
:license: MIT, see LICENSE for more details.

"""

import threading

import pytest

from pyvisa.constants import StatusCode
from pyvisa_py.prologix import PrologixInstrSession


class FakeIntfcSession:
    """Stand-in for a Prologix INTFC session recording what is written."""

    def __init__(self):
        self.interface = object()  # non-None: the session looks open
        self.intfc_lock = threading.Lock()
        self.gpib_addr = ""
        self.written = []
        # When non-empty, write() reports these (count, status) results
        # in order instead of a full successful write, to simulate
        # partial/failed writes.
        self.results = []

    def write(self, data):
        self.written.append(data)
        if self.results:
            return self.results.pop(0)
        return len(data), StatusCode.success


@pytest.fixture
def instr_session():
    session = PrologixInstrSession.__new__(PrologixInstrSession)
    session.interface = FakeIntfcSession()
    session.gpib_addr = "5"
    return session


def test_write_empty_buffer_is_a_noop(instr_session):
    """Writing an empty buffer must not raise or touch the interface."""
    count, status = instr_session.write(b"")

    assert count == 0
    assert status == StatusCode.success
    assert instr_session.interface.written == []
    assert instr_session.interface.gpib_addr == ""


@pytest.mark.parametrize(
    "data, payload",
    [
        (b"*IDN?\n", b"*IDN?\n"),
        # "+" is escaped on the wire, the trailing newline is not.
        (b"a+b\n", b"a\033+b\n"),
        (b"a\rb\r\n", b"a\033\rb\r\n"),
        (b"\033\n", b"\033\033\n"),
        (b"no terminator+", b"no terminator\033+"),
    ],
)
def test_write_reports_caller_byte_count(instr_session, data, payload):
    """The reported count is the caller's, not the escaped wire length."""
    count, status = instr_session.write(data)

    assert status == StatusCode.success
    assert instr_session.interface.written == [payload]
    assert instr_session.interface.gpib_addr == "5"
    assert count == len(data)


@pytest.mark.parametrize(
    "wire_written, want",
    [
        (0, 0),
        (1, 0),  # only the escape byte of the first "+" went out
        (2, 1),  # first "+" fully written
        (3, 1),  # second "+" stopped inside its escape sequence
        (4, 2),
    ],
)
def test_write_partial_reports_caller_byte_count(instr_session, wire_written, want):
    """A partial wire write is translated back to whole caller bytes."""
    # The interface stalls after the partial write, so the write-all
    # loop cannot make further progress.
    instr_session.interface.results = [
        (wire_written, StatusCode.success),
        (0, StatusCode.error_timeout),
    ]

    count, status = instr_session.write(b"++")

    assert instr_session.interface.written[0] == b"\033+\033+"
    assert count == want
    # A stalled continuation reports the interface error, and an
    # interface reporting no progress at all is an I/O error rather
    # than a successful short write.
    if wire_written == 0:
        assert status == StatusCode.error_io
    elif wire_written < 4:
        assert status == StatusCode.error_timeout
    else:
        assert status == StatusCode.success


def test_write_completes_partial_escape_sequence(instr_session):
    """A write stopping inside an escape sequence is continued, not left."""
    instr_session.interface.results = [(1, StatusCode.success)]

    count, status = instr_session.write(b"++")

    # The remainder is written by a second interface write, so no
    # dangling escape byte is left on the wire.
    assert instr_session.interface.written == [b"\033+\033+", b"+\033+"]
    assert status == StatusCode.success
    assert count == 2


def test_write_propagates_error_status(instr_session):
    """An interface error is reported with the bytes actually written."""
    instr_session.interface.results = [(0, StatusCode.error_timeout)]

    count, status = instr_session.write(b"*IDN?\n")

    assert count == 0
    assert status == StatusCode.error_timeout
