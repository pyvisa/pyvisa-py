"""Tests for HiSLIP asynchronous status queries."""

import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from pyvisa_py.protocols.hislip import (
    AsyncChannel,
    Instrument,
    RxHeader,
    _ChannelSocket,
    send_msg,
)


@pytest.mark.parametrize(
    ("last_message_id", "next_message_id", "expected_message_id"),
    [
        (None, 0xFFFF_FF00, 0xFFFF_FEFE),
        (0xFFFF_FFFE, 0, 0xFFFF_FFFE),
        (0, 2, 0),
    ],
)
def test_status_query_uses_most_recent_message_id(
    last_message_id, next_message_id, expected_message_id
):
    instrument = object.__new__(Instrument)
    server, client = socket.socketpair()
    server.settimeout(2)
    client.settimeout(2)
    instrument._async = _ChannelSocket(client)
    instrument._async_channel = AsyncChannel(instrument._async)
    instrument._message_id = next_message_id
    instrument.last_message_id = last_message_id
    instrument._rmt = 1
    instrument._status_query_lock = threading.Lock()
    instrument._transaction_lock = threading.Condition()
    instrument._rmt_in_flight = False
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            query = pool.submit(instrument.async_status_query)
            header = RxHeader(server)
            assert (header.msg_type, header.control_code, header.message_parameter) == (
                "AsyncStatusQuery",
                1,
                expected_message_id,
            )
            send_msg(server, "AsyncStatusResponse", 0x42, 0)
            assert query.result(timeout=2) == 0x42
    finally:
        instrument._async_channel.close()
        server.close()
