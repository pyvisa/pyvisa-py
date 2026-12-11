"""A fake gpib-ctypes library to test the GPIB session without hardware.

:copyright: 2014-2024 by PyVISA-py Authors, see AUTHORS for more details.
:license: MIT, see LICENSE for more details.

"""

import importlib
import sys
import types

import pyvisa_py
from pyvisa_py.sessions import Session

NO_SAD = 0
ALL_SAD = -1
FIRST_SAD = 0x60


class FakeGpibError(Exception):
    pass


class FakeBus:
    """Board 0 at pad 0, with listeners given as {pad: set of secondary addresses}.

    A pad mapped to None listens to its primary address and to every
    secondary address, like an instrument that ignores extended addressing.
    Every call to the library is appended to ``calls``.
    """

    def __init__(self, listeners=None):
        self.listeners = listeners or {}
        self.calls = []

    def ask(self, board, option):
        if board != 0:
            raise FakeGpibError("no such board")
        return 0

    def listener(self, board, pad, sad=NO_SAD):
        self.calls.append(("listener", board, pad, sad))
        if pad not in self.listeners:
            return False
        sads = self.listeners[pad]
        if sads is None:
            return True
        if sad == ALL_SAD:
            return bool(sads)
        if sad == NO_SAD:
            return NO_SAD in sads
        return sad in sads


class FakeGpib:
    """Stands in for gpib_ctypes.Gpib.Gpib and records the calls made on it."""

    bus: FakeBus

    def __init__(self, name=0, pad=None, sad=0, **kwargs):
        self.name = name
        self.pad = pad
        self.what = "board" if pad is None else "device"

    def _log(self, *args):
        self.bus.calls.append((self.what, *args))

    def ibloc(self):
        self._log("ibloc")

    def remote_enable(self, value):
        self._log("remote_enable", value)

    def command(self, data):
        if not isinstance(data, bytes):
            raise TypeError(f"command() needs bytes, got {type(data).__name__}")
        self._log("command", data)

    def listener(self, pad, sad=NO_SAD):
        self._log("listener", pad, sad)
        return True

    def ibsta(self):
        return 0

    def close(self):
        pass


def import_gpib_session_module(monkeypatch, bus):
    """Import pyvisa_py.gpib against a fake gpib-ctypes that uses ``bus``.

    The fresh import registers its session classes in a copy of the
    registry, so the real registrations are left alone.
    """
    gpib = types.ModuleType("gpib_ctypes.gpib")
    gpib.GpibError = FakeGpibError
    gpib.ask = lambda *a: bus.ask(*a)
    gpib.listener = lambda *a: bus.listener(*a)

    lib = types.ModuleType("gpib_ctypes.gpib.gpib")
    lib._lib = {
        name: types.SimpleNamespace(argtypes=None, restype=None)
        for name in ("ibcac", "ibgts", "ibpct")
    }
    gpib.gpib = lib

    gpib_cls = types.ModuleType("gpib_ctypes.Gpib")
    gpib_cls.Gpib = type("Gpib", (FakeGpib,), {"bus": bus})

    package = types.ModuleType("gpib_ctypes")
    package.gpib = gpib
    package.Gpib = gpib_cls

    for name, module in (
        ("gpib_ctypes", package),
        ("gpib_ctypes.gpib", gpib),
        ("gpib_ctypes.gpib.gpib", lib),
        ("gpib_ctypes.Gpib", gpib_cls),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(Session, "_session_classes", dict(Session._session_classes))
    # Record the original module and package attribute (or their absence),
    # so teardown restores them, then import a fresh copy.
    monkeypatch.setitem(sys.modules, "pyvisa_py.gpib", None)
    monkeypatch.setattr(pyvisa_py, "gpib", None, raising=False)
    del sys.modules["pyvisa_py.gpib"]
    return importlib.import_module("pyvisa_py.gpib")
