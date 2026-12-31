"""Inverters are read once a minute while nobody is watching."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from device_server.config import DeviceServerSettings
from device_server.devices.device_state import DeviceState
from device_server.polling import scheduler as module
from device_server.polling.scheduler import PollingScheduler


def make(device_type="inverter", watched=frozenset(), interval=10, **state):
    settings = DeviceServerSettings()
    settings.polling.idle_interval = 60
    device = DeviceState(
        device_id=uuid4(), serial_number="INV1", protocol_id="senergy", device_type=device_type,
        connection_id=uuid4(), remote_addr="x", poll_interval=interval,
    )
    device.data_logger_serial = "LOG1"
    manager = MagicMock()
    manager.get_device.return_value = device
    scheduler = PollingScheduler(manager, settings)
    scheduler._running = True
    scheduler._watched = watched if watched is None else set(watched)
    return scheduler, device


@pytest.mark.parametrize("device_type,watched,idle", [
    ("inverter", set(), True),
    ("inverter", {"OTHER"}, True),
    ("inverter", {"INV1"}, False),
    ("inverter", {"LOG1"}, False),      # the app knows it by its logger
    ("inverter", None, False),          # Redis down: as before
    ("battery", set(), False),          # cell health needs the samples
])
def test_who_is_idle(device_type, watched, idle):
    scheduler, device = make(device_type, watched)
    assert scheduler._is_idle(device) is idle


def test_idle_mode_can_be_switched_off():
    scheduler, device = make()
    scheduler.settings.polling.idle_interval = 0
    assert not scheduler._is_idle(device)


def test_one_sample_in_every_clock_minute(monkeypatch):
    scheduler, device = make()
    for serial in ("A", "B", "SH01GW93", "2415-5356"):
        device.serial_number = serial
        now, minutes = 1_800_000_000.0, []
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
        for poll in range(120):
            now += scheduler._seconds_to_idle_slot(device)
            minutes.append(int(now // 60))
            # reading takes a varying time; the timer may end a little early
            now += 0.1 + poll % 12 if poll % 3 else -0.02
            assert int(now // 60) == minutes[-1]
        assert minutes == list(range(minutes[0], minutes[0] + 120))


async def test_after_a_failure_the_normal_retry_applies():
    scheduler, device = make(interval=0)
    device.poll_interval = 0.01
    scheduler.settings.polling.min_interval = 0
    device.consecutive_failures = 1
    async with asyncio.timeout(1):
        assert await scheduler._wait_for_next_poll(device) is False


async def test_opening_a_page_ends_the_idle_wait_and_shutdown_too():
    scheduler, device = make()
    device.poll_interval = 0.05
    scheduler._poll_tasks[device.device_id] = MagicMock(done=lambda: True)
    watched = set()

    async def get_watched(serials):
        assert serials == ["INV1", "LOG1"]
        return set(watched)

    scheduler._get_watched = get_watched
    scheduler._seconds_to_idle_slot = lambda _: 60
    waiting = asyncio.create_task(scheduler._wait_for_next_poll(device))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    watched.add("LOG1")
    loop = asyncio.create_task(scheduler._watch_loop())
    assert await asyncio.wait_for(waiting, 1) is False

    loop.cancel()
    scheduler._watched = set()
    waiting = asyncio.create_task(scheduler._wait_for_next_poll(device))
    await asyncio.sleep(0.01)
    await scheduler.stop()
    assert await asyncio.wait_for(waiting, 1) is True


async def test_unknown_when_redis_fails():
    scheduler, device = make()

    async def broken(_):
        raise ConnectionError

    scheduler._get_watched = broken
    scheduler._poll_tasks[device.device_id] = MagicMock()
    loop = asyncio.create_task(scheduler._watch_loop())
    await asyncio.sleep(0.05)
    loop.cancel()
    assert scheduler._watched is None and not scheduler._is_idle(device)
