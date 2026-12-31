"""Measuring the highest demand of each bill."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from system_a.app.application.services import site_demand_service as service
from system_a.app.domain.entities.net_metering import BillingConfig

PKT = ZoneInfo("Asia/Karachi")
NOW = datetime(2027, 1, 20, 12, 0, tzinfo=PKT)
FOUND = {"demand_kw": 2.5, "ended_at": NOW, "measured_from": NOW - timedelta(days=7)}


@pytest.fixture
def world(monkeypatch):
    site = NS(id=uuid4(), timezone="Asia/Karachi", configuration=NS(sanctioned_load_kw=6))
    monkeypatch.setattr(service, "_billing", AsyncMock(return_value=BillingConfig(site_id=site.id, anchor_day=15)))
    demands = NS(latest=AsyncMock(return_value=[]), record=AsyncMock(), correct=AsyncMock())
    uow = NS(site_demands=demands, commit=AsyncMock(), rollback=AsyncMock())
    system_b = NS(get_import_demand=AsyncMock(return_value=FOUND))
    return uow, system_b, site


def _bill(start, until):
    return NS(cycle_start=start, measured_until=until, kw=1.0)


def _spans(system_b):
    return [tuple(t.astimezone(PKT) for t in c.args[1:]) for c in system_b.get_import_demand.await_args_list]


@pytest.mark.asyncio
async def test_first_time_starts_with_the_bill(world):
    uow, system_b, site = world
    assert await service.measure(uow, system_b, site, NOW) == date(2027, 1, 15)
    assert _spans(system_b) == [(datetime(2027, 1, 15, tzinfo=PKT), NOW)]
    assert uow.site_demands.record.await_args.args == (
        site.id, date(2027, 1, 15), NOW, 2.5, FOUND["ended_at"], FOUND["measured_from"])


@pytest.mark.asyncio
async def test_first_time_late_in_a_bill_reaches_back_seven_days_only(world):
    uow, system_b, site = world
    await service.measure(uow, system_b, site, NOW + timedelta(days=20))
    assert _spans(system_b)[0][0] == NOW + timedelta(days=13)


@pytest.mark.asyncio
async def test_only_new_readings_are_read_and_not_twice_in_ten_minutes(world):
    uow, system_b, site = world
    uow.site_demands.latest.return_value = [_bill(date(2027, 1, 15), NOW - timedelta(minutes=5))]
    await service.measure(uow, system_b, site, NOW)
    system_b.get_import_demand.assert_not_awaited()

    uow.site_demands.latest.return_value = [_bill(date(2027, 1, 15), NOW - timedelta(hours=1))]
    await service.measure(uow, system_b, site, NOW)
    assert _spans(system_b) == [(NOW - timedelta(minutes=105), NOW)]


@pytest.mark.asyncio
async def test_a_bill_that_ended_is_completed_before_the_next_starts(world):
    uow, system_b, site = world
    midnight = datetime(2027, 1, 15, tzinfo=PKT)
    uow.site_demands.latest.return_value = [_bill(date(2026, 12, 15), midnight - timedelta(minutes=53))]
    await service.measure(uow, system_b, site, midnight + timedelta(minutes=7))
    assert _spans(system_b) == [(midnight - timedelta(minutes=98), midnight), (midnight, midnight + timedelta(minutes=7))]
    assert [c.args[1] for c in uow.site_demands.record.await_args_list] == [date(2026, 12, 15), date(2027, 1, 15)]


@pytest.mark.asyncio
async def test_a_correction_stays_within_the_sanctioned_load_and_a_known_bill(world):
    uow, _, site = world
    with pytest.raises(ValueError, match="sanctioned load of 6 kW"):
        await service.correct(uow, site, None, 7, uuid4())
    with pytest.raises(ValueError, match="no such bill"):
        await service.correct(uow, site, date(2020, 1, 1), 3, uuid4())
    uow.site_demands.correct.assert_not_awaited()
    await service.correct(uow, site, None, 3, uuid4())
    uow.site_demands.correct.assert_awaited_once()


@pytest.mark.parametrize("anchor,today,bounds", [
    (15, date(2027, 1, 14), (date(2026, 12, 15), date(2027, 1, 14))),
    (15, date(2026, 12, 15), (date(2026, 12, 15), date(2027, 1, 14))),
    (1, date(2027, 2, 10), (date(2027, 2, 1), date(2027, 2, 28))),
    (31, date(2027, 2, 27), (date(2027, 1, 31), date(2027, 2, 27))),
    (31, date(2027, 2, 28), (date(2027, 2, 28), date(2027, 3, 30))),
])
def test_billing_months_for_every_billing_day(anchor, today, bounds):
    assert BillingConfig(site_id=uuid4(), anchor_day=anchor).get_billing_month_bounds(today) == bounds
