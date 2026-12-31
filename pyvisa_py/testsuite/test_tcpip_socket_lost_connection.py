# -*- coding: utf-8 -*-
"""Test TCPIP SOCKET resources whose peer is gone or does not read.

:copyright: 2014-2024 by PyVISA-py Authors, see AUTHORS for more details.
:license: MIT, see LICENSE for more details.

"""

import socket
import struct
import sys
import threading
from contextlib import closing

import pytest

from pyvisa import ResourceManager, constants, errors


@pytest.fixture
def connection():
    """An open SOCKET resource and the socket of its peer."""
    with closing(ResourceManager("@py")) as rm, socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        name = f"TCPIP::127.0.0.1::{server.getsockname()[1]}::SOCKET"
        with rm.open_resource(name, timeout=500) as inst:
            peer, _ = server.accept()
            with peer:
                yield inst, peer


def run(function, *args):
    """Call function in a thread, so that a hang fails the test."""
    result = []

    def target():
        try:
            result.append(function(*args))
        except Exception as e:
            result.append(e)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(10)
    assert result, f"{function.__name__} did not return"
    return result[0]


def reset(peer):
    """Close the connection with a RST instead of a FIN."""
    linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
    peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    peer.close()


@pytest.mark.parametrize("close", [socket.socket.close, reset])
@pytest.mark.parametrize("operation", ["clear", "flush"])
def test_clear_after_the_peer_closed(connection, operation, close):
    inst, peer = connection
    peer.sendall(b"stale")
    close(peer)

    if operation == "clear":
        error = run(inst.clear)
    else:
        error = run(inst.flush, constants.BufferOperation.discard_read_buffer)

    assert isinstance(error, errors.VisaIOError)
    assert error.error_code == constants.StatusCode.error_connection_lost


def test_clear_discards_received_data(connection):
    inst, peer = connection
    peer.sendall(b"stale" * 2000)
    assert run(inst.clear) is None

    peer.sendall(b"fresh")
    assert inst.read_bytes(5) == b"fresh"


def test_write_after_the_peer_closed(connection):
    inst, peer = connection
    reset(peer)

    def write():
        # The first write can still succeed before the reset has arrived.
        for _ in range(100):
            inst.write_raw(b"*IDN?\n")

    error = run(write)

    assert isinstance(error, errors.VisaIOError)
    assert error.error_code == constants.StatusCode.error_connection_lost


def test_write_times_out_when_the_peer_does_not_read(connection):
    inst, _ = connection

    error = run(inst.write_raw, bytes(50_000_000))

    assert isinstance(error, errors.VisaIOError)
    assert error.error_code == constants.StatusCode.error_timeout


def test_write_of_a_large_block(connection):
    inst, peer = connection
    data = bytes(range(256)) * 20_000
    received = bytearray()

    def receive():
        while len(received) < len(data):
            received.extend(peer.recv(65536))

    thread = threading.Thread(target=receive, daemon=True)
    thread.start()

    assert run(inst.write_raw, data) == len(data)
    thread.join(10)
    assert received == data
