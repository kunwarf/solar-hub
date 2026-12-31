"""The nightly billing: which days are billed, from which hours, and what a failure leaves behind."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from system_a.app.application.services import billing_scheduler_service as module
from system_a.app.domain.entities.net_metering import (
    BillingConfig, BillingMonth, BillingPrices, BillingStatus, TouConfig)
from system_a.app.domain.services.net_metering_calculator import NetMeteringCalculator

NIGHT = datetime(2027, 1, 19, 19, 30, tzinfo=timezone.utc)       # 00:30 on 20 January in Pakistan


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NIGHT.astimezone(tz)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(module, "datetime", Clock)
    undone = []

    @asynccontextmanager
    async def savepoint():
        try:
            yield
        except Exception:
            undone.append(True)
            raise

    site = NS(id=uuid4())
    config = BillingConfig(site_id=site.id, anchor_day=15, tou_config=TouConfig.default_pakistan(),
                           prices=BillingPrices(price_offpeak_import=Decimal(40), price_peak_import=Decimal(50)))
    repo = NS(savepoint=savepoint, undone=undone,
              get_billing_config_by_site=AsyncMock(return_value=config),
              get_latest_daily_snapshot=AsyncMock(return_value=None),
              get_billing_month_by_date=AsyncMock(return_value=None),
              get_billing_month_by_year_number=AsyncMock(return_value=None),
              get_billing_cycle_by_year_number=AsyncMock(return_value=None),
              get_billing_month_by_id=AsyncMock(return_value=None),
              create_billing_cycle=AsyncMock(side_effect=lambda c: c),
              create_billing_month=AsyncMock(side_effect=lambda m: m),
              upsert_daily_snapshot=AsyncMock(side_effect=lambda s: s))
    telemetry = NS(get_hourly_summaries=AsyncMock(return_value=[]))
    sites = NS(list_in_service=AsyncMock(return_value=[site]))
    return module.BillingSchedulerService(repo, telemetry, sites, NetMeteringCalculator()), repo, telemetry, site


def _hour(at, kwh):
    return NS(timestamp_hour=at, energy_consumed_kwh=None, energy_generated_kwh=None,
              energy_imported_kwh=Decimal(kwh), energy_exported_kwh=None)


def _days(repo):
    return [c.args[0].date for c in repo.upsert_daily_snapshot.await_args_list]


@pytest.mark.asyncio
async def test_first_run_bills_the_month_up_to_yesterday_at_the_site(world):
    service, repo, _, _ = world
    result = await service.run_daily_billing_job()
    assert (result.successful, result.job_date) == (1, date(2027, 1, 19))
    assert _days(repo) == [date(2027, 1, d) for d in range(15, 20)]


@pytest.mark.asyncio
@pytest.mark.parametrize("latest,first", [
    (date(2027, 1, 18), date(2027, 1, 18)),      # again, it may have been saved during that day
    (date(2027, 1, 20), date(2027, 1, 19)),      # today was already calculated by hand
    (date(2027, 1, 10), date(2027, 1, 10)),      # nights were missed, over the change of the bill
    (date(2026, 1, 1), date(2026, 11, 18)),      # never more than 62 days back
])
async def test_missed_days_are_billed_too(world, latest, first):
    service, repo, _, _ = world
    repo.get_latest_daily_snapshot.return_value = NS(date=latest)
    await service.run_daily_billing_job()
    assert _days(repo) == [first + timedelta(days=i) for i in range((date(2027, 1, 19) - first).days + 1)]


@pytest.mark.asyncio
async def test_days_and_peak_hours_follow_the_time_zone_of_the_site(world):
    service, repo, telemetry, site = world
    telemetry.get_hourly_summaries.return_value = [
        _hour(datetime(2027, 1, 16, 11, tzinfo=timezone.utc), 1),        # 16:00
        _hour(datetime(2027, 1, 16, 12, tzinfo=timezone.utc), 2)]        # 17:00, peak
    await service.run_daily_billing_job(date(2027, 1, 16))
    asked = telemetry.get_hourly_summaries.await_args.kwargs
    assert asked["start_time"].astimezone(timezone.utc) == datetime(2027, 1, 14, 19, tzinfo=timezone.utc)
    assert asked["end_time"].astimezone(timezone.utc) == datetime(2027, 1, 16, 19, tzinfo=timezone.utc)
    assert asked["for_billing"] is True
    saved = repo.upsert_daily_snapshot.await_args.args[0]
    assert (saved.import_off_kwh, saved.import_peak_kwh, saved.bill_final_rs_to_date) == (1, 2, 140)


@pytest.mark.asyncio
async def test_a_failed_reading_saves_nothing_and_does_not_stop_other_sites(world):
    service, repo, telemetry, site = world
    service._site_repo.list_in_service.return_value = [site, NS(id=uuid4())]
    telemetry.get_hourly_summaries.side_effect = [RuntimeError("System B is down")] + [[]] * 5
    result = await service.run_daily_billing_job()
    assert (result.failed, result.successful, repo.undone) == (1, 1, [True])
    assert len(_days(repo)) == 5


@pytest.mark.asyncio
async def test_the_last_day_is_billed_again_before_a_month_is_closed(world):
    service, repo, _, site = world
    month = BillingMonth(site_id=site.id, billing_month_number=11, year=2026, period_start_date=date(2026, 12, 15),
                         period_end_date=date(2027, 1, 14), status=BillingStatus.ACTIVE)
    repo.get_billing_month_by_date.return_value = month
    service._finalize_billing_month = AsyncMock(side_effect=lambda *a: _days(repo) == [date(2027, 1, 14)])
    result = await service.run_daily_billing_job(date(2027, 1, 15))
    assert result.site_results[0].finalized_month is True
    assert _days(repo) == [date(2027, 1, 14), date(2027, 1, 15)]


@pytest.mark.asyncio
async def test_a_site_without_billing_settings_is_reported(world):
    service, repo, _, _ = world
    repo.get_billing_config_by_site.return_value = None
    result = await service.run_daily_billing_job()
    assert result.site_results[0].error == "No billing configuration"
    assert _days(repo) == []
