"""
The highest demand (MDI) of a site: the highest average import over any 30
minutes in a row, for each bill.  Part of the bill depends on that number.

Raw readings are kept for 7 days, so it is measured every hour and stored.
"""
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Optional
from uuid import UUID
from zoneinfo import ZoneInfo

from ...domain.entities.net_metering import BillingConfig
from ...infrastructure.database.repositories.admin_repository import (
    SQLAlchemyElectricityProviderRepository,
    SQLAlchemyProviderBillingScheduleRepository,
)
from ...infrastructure.database.repositories.net_metering_repository import SQLAlchemyNetMeteringRepository
from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError
from .billing_config_resolver import BillingConfigResolver

logger = logging.getLogger(__name__)

RAW_DAYS = 7
FRESH = timedelta(minutes=10)
OVERLAP = timedelta(minutes=45)      # read again: half hours still open, and late readings
EARLIER_BILLS = 12


def _zone(site) -> ZoneInfo:
    return ZoneInfo(site.timezone or "Asia/Karachi")


async def billing_settings(uow, site) -> Optional[BillingConfig]:
    """The billing settings of the site, the same as the bills use."""
    session = uow._session
    return await BillingConfigResolver(
        SQLAlchemyNetMeteringRepository(session), uow.sites,
        SQLAlchemyElectricityProviderRepository(session), SQLAlchemyProviderBillingScheduleRepository(session),
    ).resolve(site.id)


async def _billing(uow, site) -> BillingConfig:
    """Without any settings, the usual billing day."""
    return await billing_settings(uow, site) or BillingConfig(site_id=site.id)


async def measure(uow, system_b: SystemBClient, site, now: Optional[datetime] = None) -> date:
    """Bring the measurement of this bill up to date; returns the first day of the bill."""
    zone = _zone(site)
    now = (now or datetime.now(timezone.utc)).astimezone(zone)
    billing = await _billing(uow, site)
    cycle, _ = billing.get_billing_month_bounds(now.date())
    last = next(iter(await uow.site_demands.latest(site.id)), None)
    oldest = now - timedelta(days=RAW_DAYS)
    until = last.measured_until if last else None
    if until and last.cycle_start == cycle and now - until < FRESH:
        return cycle

    def begins(day: date) -> datetime:
        return datetime.combine(day, time(), zone)

    spans = [(cycle, begins(cycle), now)]
    if until and last.cycle_start < cycle and until < begins(cycle):
        # The last hours of the bill that just ended.
        spans.insert(0, (last.cycle_start, begins(last.cycle_start), begins(cycle)))
    for start_day, begin, end in spans:
        begin = max(begin, oldest, until - OVERLAP if until else oldest)
        if begin >= end:
            continue
        found = await system_b.get_import_demand(
            site.id, begin.astimezone(timezone.utc), end.astimezone(timezone.utc))
        await uow.site_demands.record(
            site.id, start_day, end, found["demand_kw"], found["ended_at"], found["measured_from"])
    await uow.commit()
    return cycle


async def current(uow, system_b: SystemBClient, site) -> Dict[str, Any]:
    """The highest demand of this bill, and of the bills before it."""
    try:
        cycle = await measure(uow, system_b, site)
    except SystemBClientError as e:
        logger.warning("The highest demand of site %s was not measured: %s", site.id, e)
        cycle, _ = (await _billing(uow, site)).get_billing_month_bounds(datetime.now(_zone(site)).date())
    bills = await uow.site_demands.latest(site.id, EARLIER_BILLS + 1)
    now = next((b for b in bills if b.cycle_start == cycle), None)

    def told(bill) -> Dict[str, Any]:
        at, since = (t.astimezone(_zone(site)).isoformat() if t else None
                     for t in (bill.measured_at, bill.measured_from))
        return {
            "cycle_start": bill.cycle_start.isoformat(), "kw": bill.kw, "measured_kw": bill.measured_kw,
            "measured_at": at, "measured_from": since, "corrected": bill.corrected_kw is not None,
        }

    return {
        **(told(now) if now else {"cycle_start": cycle.isoformat(), "kw": None, "measured_kw": None,
                                  "measured_at": None, "measured_from": None, "corrected": False}),
        "earlier": [told(b) for b in bills if b.cycle_start < cycle and b.kw is not None],
    }


async def correct(uow, site, cycle_start: Optional[date], kw: Optional[float], user_id: UUID) -> None:
    """Use the number on the bill, or with None the measured one again."""
    config = site.configuration
    limit = float(config.sanctioned_load_kw) if config and config.sanctioned_load_kw else None
    if kw is not None and limit and kw > limit:
        raise ValueError(f"The highest demand cannot be above the sanctioned load of {limit:g} kW")
    now = datetime.now(_zone(site))
    this_bill, _ = (await _billing(uow, site)).get_billing_month_bounds(now.date())
    cycle_start = cycle_start or this_bill
    if cycle_start != this_bill and cycle_start not in [
            b.cycle_start for b in await uow.site_demands.latest(site.id, EARLIER_BILLS + 1)]:
        raise ValueError("There is no such bill")
    await uow.site_demands.correct(site.id, cycle_start, kw, user_id, now)
    await uow.commit()


async def measure_all_sites(uow, system_b: SystemBClient) -> None:
    """The hourly job.  One site that fails does not stop the others."""
    done = 0
    for site_id in await uow.site_demands.sites_with_inverters():
        try:
            await measure(uow, system_b, await uow.sites.get_by_id(site_id))
            done += 1
        except Exception as e:
            await uow.rollback()
            logger.warning("The highest demand of site %s was not measured: %s", site_id, e)
    logger.info("Highest demand measured for %d sites", done)
