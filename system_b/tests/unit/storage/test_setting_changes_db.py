"""
Change history read from the stored commands, against a real PostgreSQL.

Skipped unless COMMAND_QUEUE_TEST=1 (see test_command_queue_db.py).
"""
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.infrastructure.database.repositories.command_repository import CommandRepository
from device_server.config import DeviceRegistryDBSettings
from device_server.storage.command_db_client import CommandDatabaseClient

pytestmark = pytest.mark.skipif(not os.environ.get("COMMAND_QUEUE_TEST"), reason="COMMAND_QUEUE_TEST is not set")
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
async def db():
    client = CommandDatabaseClient(DeviceRegistryDBSettings())
    await client.connect()
    async with client.session_factory() as session:      # never committed
        device, minutes = uuid4(), iter(range(100))

        async def add(results=None, status="completed", by="u1", command_type="update_settings", device_id=device):
            at = START + timedelta(minutes=next(minutes))
            row = {"id": uuid4(), "device_id": device_id, "site_id": uuid4(), "device_serial": "HISTTEST",
                   "command_type": command_type, "status": status, "priority": 4, "retry_count": 0,
                   "created_at": at, "completed_at": at,
                   "command_params": json.dumps({"settings": {"a": 1}, "updated_by": by}),
                   "result": json.dumps({"results": results}) if results else None}
            casts = {"command_params": "::jsonb", "result": "::jsonb"}
            await session.execute(text(
                f"INSERT INTO device_commands ({', '.join(row)}) VALUES "
                f"({', '.join('CAST(:%s AS jsonb)' % k if k in casts else ':' + k for k in row)})"), row)
            return row["id"]

        yield add, CommandRepository(session), device
        await session.rollback()
    await client.disconnect()


async def test_saves_are_paged_newest_first_without_other_commands(db):
    add, repo, device = db
    first, second = await add(), await add(status="failed")
    await add(command_type="query_settings")
    await add(status="pending")
    await add(device_id=uuid4())
    assert [s["id"] for s in await repo.get_setting_saves(device)] == [second, first]
    assert [s["id"] for s in await repo.get_setting_saves(device, limit=1, offset=1)] == [first]


async def test_last_write_of_each_setting(db):
    add, repo, device = db
    await add({"a": {"status": "saved", "value": 1}, "b": {"status": "saved", "value": True}}, by="u1")
    await add({"a": {"status": "saved", "value": 2.5}}, by="u2")
    await add({"a": {"status": "rejected", "requested": 9}}, status="failed", by="u3")
    await add({"c": {"status": "not_confirmed", "requested": 7, "value": None}}, status="failed", by="u3")
    await add(None, status="timeout")
    last = {w["key"]: (w["value"], w["confirmed"], w["params"]) for w in await repo.get_last_setting_saves(device)}
    assert last == {
        "a": (2.5, True, {"updated_by": "u2"}),
        "b": (True, True, {"updated_by": "u1"}),
        "c": (7, False, {"updated_by": "u3"}),
    }
