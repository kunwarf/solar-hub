"""
Ghost-frame drain must size frames from the MBAP length, not header[8].

Prod 2026-12-08 (inverter 2630-25150020PH): an exception ghost frame
``3a40 0000 0003 01 83 02`` (exception 2, no body).  The old code read
header[8]=2 more bytes, eating the start of the NEXT real response.
"""
import asyncio
import struct

import pytest

from device_server.devices.adapter_factory import TCPModbusAdapter


class _Conn:
    """Byte-stream fake: read(n) pops n bytes; read_available pops the rest."""

    serial_number = "TEST"

    def __init__(self, stream: bytes):
        self.buf = bytearray(stream)
        self.writes = []

    async def write(self, data, timeout=None):
        self.writes.append(bytes(data))

    async def read(self, n, timeout=None):
        if len(self.buf) < n:
            raise asyncio.TimeoutError("short read")
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    async def read_available(self, max_bytes=8192, timeout=0.1):
        out = bytes(self.buf[:max_bytes])
        del self.buf[:max_bytes]
        return out

    async def close(self):
        pass


def _exc_frame(tid, code=2):
    return struct.pack(">HHHBBB", tid, 0, 3, 1, 0x83, code)


def _read_frame(tid, regs):
    body = b"".join(struct.pack(">H", r) for r in regs)
    return struct.pack(">HHHBBB", tid, 0, 3 + len(body), 1, 0x03, len(body)) + body


def _adapter(conn, last_tid):
    a = TCPModbusAdapter.__new__(TCPModbusAdapter)
    a.connection = conn
    a.unit_id = 1
    a.timeout = 0.1
    a._transaction_id = last_tid
    a._modbus_lock = asyncio.Lock()
    a._consecutive_desync = 0
    a._desync_reconnect_threshold = 20
    return a


@pytest.mark.parametrize("header,expected", [
    (bytes.fromhex("3a400000000301") + b"\x83\x02", 0),   # prod exception frame
    (_read_frame(1, [7, 8, 9, 10])[:9], 8),              # 4-register reply
    (bytes.fromhex("000100000002") + b"\x01\x83\x02", 0),  # malformed short length
])
def test_mbap_remaining(header, expected):
    assert TCPModbusAdapter._mbap_remaining(header) == expected


async def test_exception_ghost_does_not_eat_next_frame():
    # Request will use tid 0x3A41; stream holds the stale exception for 0x3A40
    # followed by two stale read replies (2-deep queue) then ours.
    stream = _exc_frame(0x3A40) + _read_frame(0x3A41, [111, 222])
    conn = _Conn(stream)
    a = _adapter(conn, last_tid=0x3A40)   # next tid = 0x3A41
    # diff is -1 → mismatch raised, ghost body (0 bytes) consumed, then the
    # error path drains what is left.  Crucially the real frame was intact:
    with pytest.raises(ValueError, match="Transaction ID mismatch"):
        await a._read_holding_regs(0x1000, 2)


async def test_deep_queue_recovers_past_exception_ghost():
    # Our tid = 0x3A42; queue: exception(0x3A40), reply(0x3A41), ours(0x3A42).
    stream = (_exc_frame(0x3A40) + _read_frame(0x3A41, [1, 2])
              + _read_frame(0x3A42, [0x1234, 0x5678]))
    a = _adapter(_Conn(stream), last_tid=0x3A41)
    # With header[8] the exception frame would swallow 2 bytes of the next
    # header and recovery would never find 0x3A42.
    assert await a._read_holding_regs(0x1000, 2) == [0x1234, 0x5678]


async def test_recovered_frame_that_is_an_exception_raises_exception():
    stream = _exc_frame(0x3A40) + _read_frame(0x3A41, [1]) + _exc_frame(0x3A42, code=3)
    a = _adapter(_Conn(stream), last_tid=0x3A41)
    with pytest.raises(ValueError, match="Modbus exception: 3"):
        await a._read_holding_regs(0x1000, 1)
