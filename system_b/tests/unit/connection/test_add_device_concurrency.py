"""A slow step while adding one device must not hold up the others."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from device_server.devices.device_manager import DeviceManager


def arguments(serial):
    connection = MagicMock(connection_id=uuid4(), remote_addr=serial, logger_serial=None, close=AsyncMock())
    identified = SimpleNamespace(serial_number=serial, model=None, manufacturer=None, extra_data=None)
    protocol = SimpleNamespace(
        protocol_id="senergy", device_type=SimpleNamespace(value="inverter"),
        polling=SimpleNamespace(default_interval=10),
    )
    return connection, identified, protocol


async def test_devices_are_added_side_by_side_and_again_on_reconnect():
    manager = DeviceManager(MagicMock())
    manager._adapter_factory = MagicMock()
    gate, ready = asyncio.Event(), []

    async def added(device_id, state):
        if state.serial_number == "SLOW":
            await gate.wait()
        ready.append(state.serial_number)

    manager._on_device_added = added
    slow = asyncio.create_task(manager.add_device(*arguments("SLOW")))
    await asyncio.sleep(0)
    async with asyncio.timeout(1):
        first = await manager.add_device(*arguments("QUICK"))
        assert ready == ["QUICK"]
        assert await manager.add_device(*arguments("QUICK")) == first     # reconnect
    assert ready == ["QUICK", "QUICK"]
    gate.set()
    await slow
    assert ready == ["QUICK", "QUICK", "SLOW"]
