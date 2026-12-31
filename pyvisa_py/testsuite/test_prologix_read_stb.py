# -*- coding: utf-8 -*-
"""Test reading the status byte of instruments behind a Prologix adapter.

:copyright: 2014-2024 by PyVISA-py Authors, see AUTHORS for more details.
:license: MIT, see LICENSE for more details.

"""

import socket
import threading
from contextlib import closing

import pytest

from pyvisa import ResourceManager

MAV = 16


class FakeAdapter(threading.Thread):
    """A Prologix TCPIP adapter with an instrument at every GPIB address."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        #: Commands received from the host, without line endings.
        self.commands: list[bytes] = []

    def run(self) -> None:
        address = b""
        # Responses waiting in the output queue of each instrument
        output: dict[bytes, bytes] = {}
        conn, _ = self.server.accept()
        with conn, conn.makefile("rb") as lines:
            for line in lines:
                command = line.strip()
                self.commands.append(command)
                if command.startswith(b"++addr "):
                    address = command.split()[1]
                elif command == b"*IDN?":
                    output[address] = b"instrument " + address + b"\n"
                elif command == b"++spoll":
                    conn.sendall(b"%d\r\n" % (MAV if output.get(address) else 0))
                elif command == b"++read eoi":
                    conn.sendall(output.pop(address, b""))


@pytest.fixture
def adapter():
    fake = FakeAdapter()
    fake.start()
    with closing(fake.server):
        yield fake


def test_read_stb_does_not_read_the_response(adapter):
    """Polling the status byte must leave the response for the next read."""
    with closing(ResourceManager("@py")) as rm:
        with (
            rm.open_resource(
                f"PRLGX-TCPIP0::127.0.0.1::{adapter.port}::INTFC"
            ) as intfc,
            rm.open_resource("GPIB0::5::INSTR") as inst1,
            rm.open_resource("GPIB0::6::INSTR") as inst2,
        ):
            intfc.timeout = 1000

            # Before anything was written to the instruments
            assert inst1.read_stb() == 0

            for inst, response in ((inst1, "instrument 5"), (inst2, "instrument 6")):
                inst.write("*IDN?")
                assert inst.read_stb() == MAV
                assert inst.read_stb() == MAV
                assert b"++read eoi" not in adapter.commands

                assert inst.read().strip() == response
                assert inst.read_stb() == 0
                assert adapter.commands.count(b"++read eoi") == 1
                adapter.commands.clear()
