"""
The highest 30-minute import of a site, against a real TimescaleDB.

Skipped unless COMMAND_QUEUE_TEST=1 (see test_command_queue_db.py).
"""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.infrastructure.database.repositories.telemetry_repository import TelemetryRepository
from device_server.config import DeviceRegistryDBSettings
from device_server.storage.command_db_client import CommandDatabaseClient

pytestmark = pytest.mark.skipif(not os.environ.get("COMMAND_QUEUE_TEST"), reason="COMMAND_QUEUE_TEST is not set")
START = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=12)


@pytest.fixture
async def db():
    client = CommandDatabaseClient(DeviceRegistryDBSettings())
    await client.connect()
    async with client.session_factory() as session:      # never committed
        site = uuid4()

        async def add(watts_at, minutes, device=None, metric="grid_w"):
            device = device or uuid4()
            await session.execute(
                text("INSERT INTO telemetry_raw (time, device_id, site_id, metric_name, metric_value) "
                     "VALUES (:time, :device, :site, :metric, :watts)"),
                [{"time": START + timedelta(minutes=m), "device": device, "site": site, "metric": metric,
                  "watts": float(watts_at(m))} for m in minutes])

        async def highest(until=720):
            found = await TelemetryRepository(session).get_import_demand(
                site, START, START + timedelta(minutes=until))
            at = found["ended_at"]
            return found["demand_kw"], at and (at - START) // timedelta(minutes=1)

        yield add, highest
        await session.rollback()
    await client.disconnect()


async def test_any_thirty_minutes_in_a_row(db):
    add, highest = db
    # 20 minutes at 3 kW, not on a clock half hour: 2 of 3 parts of the best half hour.
    await add(lambda m: 3000 if 50 <= m < 70 else 0, range(0, 120))
    kw, ended = await highest()
    assert kw == pytest.approx(2.0) and 70 <= ended <= 80


async def test_inverters_are_added_as_the_meter_sees_them(db):
    add, highest = db
    await add(lambda m: 2000, range(0, 60))
    await add(lambda m: -500, range(0, 60), metric="grid_power_w")
    assert (await highest())[0] == pytest.approx(1.5)


async def test_export_is_no_demand(db):
    add, highest = db
    await add(lambda m: -900, range(0, 60))
    assert (await highest())[0] == 0


async def test_half_hours_with_missing_readings_do_not_count(db):
    add, highest = db
    await add(lambda m: 5000, [*range(0, 20), *range(40, 60)])
    assert await highest() == (None, None)


async def test_the_running_five_minutes_wait(db):
    add, highest = db
    await add(lambda m: 6000 if m == 30 else 1000, range(0, 31))
    assert await highest(until=31) == (pytest.approx(1.0), 30)
