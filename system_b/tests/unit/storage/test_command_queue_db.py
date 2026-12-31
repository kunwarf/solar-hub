"""
Command queue rules against a real PostgreSQL.

Skipped unless COMMAND_QUEUE_TEST=1; uses the TIMESCALE_* settings, so point
those at a test database.  Only rows made here are touched and removed.
"""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from device_server.config import DeviceRegistryDBSettings
from device_server.storage.command_db_client import CommandDatabaseClient
from device_server.storage.device_registry_client import DeviceRegistryClient

pytestmark = pytest.mark.skipif(not os.environ.get("COMMAND_QUEUE_TEST"), reason="COMMAND_QUEUE_TEST is not set")
NOW = datetime.now(timezone.utc)


@pytest.fixture
async def queue():
    client = CommandDatabaseClient(DeviceRegistryDBSettings())
    await client.connect()
    client.prefix = f"QT{uuid4().hex[:8]}"

    async def add(serial, **values):
        row = {"id": uuid4(), "device_id": uuid4(), "site_id": uuid4(), "device_serial": client.prefix + serial,
               "command_type": "query_settings", "status": "pending", "priority": 5,
               "created_at": NOW, "retry_count": 0, **values}
        async with client.session_factory() as session:
            await session.execute(text(
                f"INSERT INTO device_commands ({', '.join(row)}) VALUES ({', '.join(':' + k for k in row)})"), row)
            await session.commit()
        return row["id"]

    async def status(command_id):
        async with client.session_factory() as session:
            return (await session.execute(
                text("SELECT status, error_message FROM device_commands WHERE id = :id"), {"id": command_id})).one()

    async def fetch(*serials, limit=10):
        rows = await client.fetch_pending_commands(limit, [client.prefix + s for s in serials])
        return [r["id"] for r in rows if r["device_serial"] and r["device_serial"].startswith(client.prefix)]

    client.add, client.status, client.fetch = add, status, fetch
    yield client
    async with client.session_factory() as session:
        await session.execute(text("DELETE FROM device_commands WHERE device_serial LIKE :p"), {"p": client.prefix + "%"})
        await session.commit()
    await client.disconnect()


async def test_offline_devices_do_not_use_up_the_limit(queue):
    for i in range(15):
        await queue.add(f"OFF{i}", priority=1)
    wanted = await queue.add("ON")
    assert await queue.fetch("ON") == [wanted]


async def test_each_device_gets_its_next_command_saves_first(queue):
    await queue.add("A", priority=7)
    save = await queue.add("A", priority=4, created_at=NOW + timedelta(seconds=1))
    other = await queue.add("B", priority=7)
    assert await queue.fetch("A", "B") == [save, other]


async def test_not_due_expired_and_logger_commands_are_left_alone(queue):
    await queue.add("A", scheduled_at=NOW + timedelta(hours=1))
    await queue.add("A", expires_at=NOW - timedelta(minutes=1))
    await queue.add("A", command_type="reboot_datalogger")
    assert await queue.fetch("A") == []


async def test_only_one_worker_can_claim_a_command(queue):
    command = await queue.add("A")
    assert await queue.mark_sent(command) is True
    assert await queue.mark_sent(command) is False


async def test_commands_abandoned_by_a_stopped_server_end(queue):
    old, recent = NOW - timedelta(minutes=11), NOW - timedelta(minutes=4)
    abandoned = await queue.add("A", status="sent", sent_at=old)
    running = await queue.add("A", status="sent", sent_at=recent)
    reboot = await queue.add("A", status="sent", sent_at=old, command_type="reboot_datalogger")
    await queue.expire_stale_commands()
    status, message = await queue.status(abandoned)
    assert status == "timeout" and "server stopped" in message
    assert (await queue.status(running))[0] == "sent"
    assert (await queue.status(reboot))[0] == "sent"


async def test_an_announced_logger_takes_over_the_inverter(queue):
    registry = DeviceRegistryClient()
    await registry.connect()
    old, new, inverter = (queue.prefix + s for s in ("OLD", "NEW", "INV"))
    async with queue.session_factory() as session:
        for serial, meta in ((old, f'{{"inverter_serial": "{inverter}", "keep": 1}}'), (new, None)):
            await session.execute(text(
                "INSERT INTO device_registry (device_id, device_type, serial_number, connection_status, metadata) "
                "VALUES (:id, 'inverter', :s, 'connected', CAST(:m AS jsonb))"), {"id": uuid4(), "s": serial, "m": meta})
        await session.commit()
    try:
        assert await registry.link_logger(new, inverter) is True
        assert await registry.get_device_by_inverter_serial(inverter) == new
        async with queue.session_factory() as session:
            meta = (await session.execute(text(
                "SELECT metadata FROM device_registry WHERE serial_number = :s"), {"s": old})).scalar_one()
        assert meta == {"keep": 1}
        assert await registry.link_logger(queue.prefix + "UNKNOWN", inverter) is False
        assert await registry.get_device_by_inverter_serial(inverter) == new
    finally:
        async with queue.session_factory() as session:
            await session.execute(text("DELETE FROM device_registry WHERE serial_number LIKE :p"), {"p": queue.prefix + "%"})
            await session.commit()
        await registry.disconnect()
