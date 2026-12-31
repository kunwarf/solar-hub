"""A Modbus data logger announces its serial (frame 0x07), then speaks Modbus."""
import asyncio
import importlib.util
import struct
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from device_server.connection.connection_manager import ConnectionManager
from device_server.devices.device_manager import DeviceManager

FIRMWARE = Path(__file__).resolve().parents[4] / "esp32_datalogger"
SERIAL = "SH01GW93WJYX8YR0"


def frame(serial: str) -> bytes:
    return struct.pack(">BI", 0x07, len(serial)) + serial.encode()


async def run_lifecycle(data: bytes):
    """Feed bytes to a connection; return it with what the prober found left."""
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    connection = MagicMock(reader=reader, logger_serial=None, remote_addr="test", bridged=False)
    connection.read = lambda n, timeout=None: reader.readexactly(n)
    connection.close = AsyncMock()
    manager = ConnectionManager.__new__(ConnectionManager)
    manager._total_failed = 0
    manager._cleanup_connection = AsyncMock()
    left = []

    async def identify(conn):
        reader.feed_eof()
        left.append(await reader.read())

    manager._identify_device = identify
    await manager._connection_lifecycle(connection)
    return connection, left


async def test_announced_serial_is_kept_and_consumed_before_probing():
    connection, left = await run_lifecycle(frame("sh01-gw93-wjyx-8yr0") + b"modbus")
    assert connection.logger_serial == SERIAL
    assert left == [b"modbus"]
    assert connection.bridged is False


async def test_older_loggers_send_nothing_and_are_probed_as_before():
    connection, left = await run_lifecycle(b"")
    assert connection.logger_serial is None
    assert left == [b""]


def test_a_swapped_inverter_loses_the_logger():
    manager = DeviceManager.__new__(DeviceManager)
    old, new = uuid4(), uuid4()
    manager._devices = {
        old: SimpleNamespace(serial_number="OLD", data_logger_serial=SERIAL),
        new: SimpleNamespace(serial_number="NEW", data_logger_serial=None),
    }
    manager._devices_by_serial = {"OLD": old, "NEW": new}
    manager.assign_logger(new, SERIAL)
    assert manager.get_device_by_serial(SERIAL).serial_number == "NEW"
    assert set(manager.get_connected_serials(exclude={old})) == {"NEW", SERIAL}


# ---- firmware (runs under CPython with its board modules replaced) --------------------

@pytest.fixture
def bridge(monkeypatch):
    if not FIRMWARE.exists():
        pytest.skip("firmware not present in this checkout")
    answer = {}
    config = {
        "modbus_bridge": {"server_host": "h", "server_port": 1},
        "device": {"serial": SERIAL}, "api": {}, "rtu": {},
    }
    for name, attrs in {
        "config": {"get_config": lambda: config},
        "log_buffer": {"log_print": lambda *a: None},
        "http_utils": {"http_post_json": lambda url, data: (200, dict(answer))},
    }.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("fw_modbus_bridge", FIRMWARE / "modbus_bridge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sock = MagicMock()
    monkeypatch.setattr(module, "socket", MagicMock(socket=MagicMock(return_value=sock)))
    instance = module.ModbusBridge(MagicMock())
    instance.answer, instance.sock = answer, sock
    return instance


def test_firmware_announces_itself_only_when_the_server_understands_it(bridge):
    bridge.register_device()                       # older server: no such field
    assert bridge.connect()
    bridge.sock.sendall.assert_not_called()

    bridge.answer["accepts_identity"] = True
    bridge.register_device()
    assert bridge.connect()
    bridge.sock.sendall.assert_called_once_with(frame(SERIAL))


def test_firmware_registers_before_it_connects(bridge):
    order = []
    bridge.register_device = lambda: order.append("register") or True

    def connect():
        order.append("connect")
        bridge._running = False
        bridge._connected = True
        return True

    bridge.connect = connect
    bridge._recv_exact = lambda n: None
    bridge.run()
    assert order == ["register", "connect"]
