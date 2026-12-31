"""Commands run side by side for different devices, one at a time per device."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from device_server.workers.command_worker import CommandWorker


class Fleet:
    """A queue and an executor whose commands take as long as the test wants."""

    def __init__(self, **worker_args):
        self.queue, self.log, self.failed = [], [], {}
        self.gates = {}
        self.devices = {}
        self.device_manager = SimpleNamespace(get_device_by_serial=self.devices.get)
        self.worker = CommandWorker(**{"poll_interval": 0.01, "batch_size": 50, **worker_args})
        self.worker.set_executor(self)
        self.worker.set_fetch_pending(self.fetch)
        self.worker.set_mark_sent(self.claim)
        self.worker.set_mark_failed(self.fail)

    def add(self, serial, name, *aliases):
        state = self.devices.setdefault(serial, SimpleNamespace(device_id=uuid4()))
        for alias in aliases:
            self.devices[alias] = state
        self.queue.append({"id": name, "device_id": uuid4(), "device_serial": serial,
                           "command_type": "t", "command_params": {"name": name}})

    async def fetch(self, limit):
        return self.queue[:limit]

    async def claim(self, command_id):
        before = len(self.queue)
        self.queue = [c for c in self.queue if c["id"] != command_id]
        return len(self.queue) < before

    async def fail(self, command_id, error, result=None):
        self.failed[command_id] = error

    async def execute(self, device_id, command_type, command_params, device_serial):
        name = command_params["name"]
        self.log.append(f"start {name}")
        if name in self.gates:
            await self.gates[name].wait()
        self.log.append(f"end {name}")
        return {"success": True}


async def until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


async def test_a_slow_device_does_not_hold_up_the_others():
    fleet = Fleet()
    fleet.gates["slow"] = asyncio.Event()
    fleet.add("A", "slow")
    fleet.add("B", "quick")
    await fleet.worker.start()
    await until(lambda: "end quick" in fleet.log)
    assert "end slow" not in fleet.log
    fleet.gates["slow"].set()
    await fleet.worker.stop()
    assert "end slow" in fleet.log


async def test_one_device_gets_its_commands_in_order_also_under_its_logger_serial():
    fleet = Fleet()
    fleet.gates["first"] = asyncio.Event()
    fleet.add("INV", "first", "LOGGER")
    fleet.add("LOGGER", "second")
    await fleet.worker.start()
    await asyncio.sleep(0.1)
    assert fleet.log == ["start first"]
    fleet.gates["first"].set()
    await until(lambda: "end second" in fleet.log)
    await fleet.worker.stop()
    assert fleet.log == ["start first", "end first", "start second", "end second"]


async def test_a_command_claimed_elsewhere_is_not_executed():
    fleet = Fleet()
    fleet.add("A", "taken")
    fleet.worker.set_mark_sent(AsyncMock(return_value=False))
    await fleet.worker._process_pending_commands()
    await fleet.worker.wait_idle()
    assert fleet.log == []


async def test_a_hanging_command_is_given_up_and_the_device_freed():
    fleet = Fleet(command_timeout=0.05)
    fleet.gates["hangs"] = asyncio.Event()
    fleet.add("A", "hangs")
    fleet.add("A", "next")
    await fleet.worker.start()
    await until(lambda: "end next" in fleet.log)
    await fleet.worker.stop()
    assert "did not finish" in fleet.failed["hangs"]


async def test_no_more_than_max_concurrent_run():
    fleet = Fleet(max_concurrent=2)
    for i in range(5):
        fleet.gates[f"c{i}"] = asyncio.Event()
        fleet.add(f"S{i}", f"c{i}")
    await fleet.worker.start()
    await asyncio.sleep(0.1)
    assert len(fleet.log) == 2
    for gate in fleet.gates.values():
        gate.set()
    await until(lambda: len(fleet.log) == 10)
    await fleet.worker.stop()


async def test_busy_devices_are_left_out_of_the_fetch():
    fleet = Fleet()
    fleet.gates["slow"] = asyncio.Event()
    fleet.add("A", "slow")
    fetch = AsyncMock(side_effect=[list(fleet.queue), []])
    seen = []
    fleet.worker.set_fetch_pending(fetch)
    fleet.worker.set_connected_serials(lambda busy: seen.append(busy) or ["B"])
    await fleet.worker._process_pending_commands()
    await fleet.worker._process_pending_commands()
    assert seen == [set(), {fleet.devices["A"].device_id}]
    assert fetch.await_args.kwargs["serials"] == ["B"]
    fleet.gates["slow"].set()
    await fleet.worker.wait_idle()
