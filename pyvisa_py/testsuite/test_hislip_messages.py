"""Tests for validation of messages received from a HiSLIP server."""

import socket

import pytest

from pyvisa_py.protocols.hislip import (
    AsyncInterrupted,
    AsyncLockResponse,
    AsyncMaxMsgSizeResponse,
    Error,
    FatalError,
    receive_bounded,
    send_msg,
)


@pytest.fixture
def pair():
    server, client = socket.socketpair()
    server.settimeout(1)
    client.settimeout(1)
    yield server, client
    server.close()
    client.close()


def test_receive_bounded_consumes_everything_but_keeps_limit(pair):
    server, client = pair
    server.sendall(b"abcdefghij" + b"next")

    assert receive_bounded(client, 10, limit=4) == b"abcd"
    # The rest of the payload was consumed, so the stream is at the next message.
    assert client.recv(4) == b"next"


def test_error_with_device_defined_code(pair):
    server, client = pair
    send_msg(server, "Error", 200, 0, b"vendor failure")

    message = Error(client)

    assert message.error_code == "device-defined error 200"
    assert message.error_message == b"vendor failure"


def test_fatal_error_payload_is_bounded(pair):
    server, client = pair
    send_msg(server, "FatalError", 1, 0, b"x" * 5_000)
    send_msg(server, "Interrupted", 0, 0)

    message = FatalError(client)

    assert message.error_code == "Poorly formed message header"
    assert len(message.error_message) == 4096
    # The oversized payload was fully consumed.
    assert client.recv(16)[:2] == b"HS"


def test_lock_response_with_unknown_code(pair):
    server, client = pair
    send_msg(server, "AsyncLockResponse", 99, 0)

    assert AsyncLockResponse(client).lock_response == "unknown (99)"


def test_invalid_fields_raise_runtime_error_not_assertion(pair):
    server, client = pair
    send_msg(server, "AsyncInterrupted", 1, 0x10)

    with pytest.raises(RuntimeError, match="control_code is 1, expected 0"):
        AsyncInterrupted(client)


def test_max_msg_size_response_requires_8_byte_payload(pair):
    server, client = pair
    send_msg(server, "AsyncMaxMsgSizeResponse", 0, 0, b"\x00\x01")

    with pytest.raises(RuntimeError, match="payload_length is 2, expected 8"):
        AsyncMaxMsgSizeResponse(client)
