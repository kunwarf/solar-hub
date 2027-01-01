"""
The days of every inverter: a plan each morning, the comparison with what really
happened the next morning, and, where a person allowed it, sending the plan.

Runs every 2 minutes for all inverters.  Reads and plans cost the inverter one
settings read a day; the rest comes from readings that arrive anyway.
"""
import asyncio
import logging
import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from ...config import get_settings
from ...domain.entities.device import DeviceType
from ...infrastructure.cache.telemetry_cache import TelemetryCacheReader
from ...infrastructure.database.connection import DatabaseManager, get_unit_of_work
from ...infrastructure.database.models.inverter_goal_model import GoalDayModel, InverterGoalModel
from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError
from . import goal_settings as gs
from . import site_demand_service
from .goal_planner import DAY_START, GOALS, SLOTS, STEP, Home, clock, replay
from .goal_service import (
    LOAD_METRICS, PV_METRICS, TYPICAL_KWH, GoalError, _typical, home_and_solar, own_share, peak_hours, preview,
    profile_from, read_history,
)
from .outage_prediction_service import OutagePredictionService
from .settings_commands import read_settings, save_settings

logger = logging.getLogger(__name__)

AT_ONCE = 8                         # inverters looked at together
RETRY = timedelta(minutes=30)       # after a failed read or save
PAUSE = timedelta(minutes=10)       # between two plans that the system makes itself
MAX_PLANS, MAX_WRITES = 12, 6       # a day: new plans, and saves of the same setting
OFF_PLAN = 10                       # % battery away from the plan ...
OFF_PLAN_FOR = timedelta(minutes=30)
STEADY_GRID = timedelta(minutes=5)  # after an outage, before anything is planned
SUMMARY_READY = timedelta(minutes=30)       # after 06:00, for the last hourly averages
GRID_METRICS = ("grid_w", "grid_power_w")
SOC_METRICS = ("battery_soc_pct", "battery_capacity_pct")
GRID_CHARGE_POWER = {gs.SENERGY: "maximum_grid_charge_power", gs.POWDRIVE: "grid_charge_battery_current_a"}


def day_of(local: datetime) -> date:
    return (local - timedelta(hours=DAY_START)).date()


def day_start(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(DAY_START), zone)


def zone_of(site) -> ZoneInfo:
    return ZoneInfo(site.timezone or "Asia/Karachi")


def sendable(changes: List[Dict[str, Any]], locked) -> List[Dict[str, Any]]:
    """Settings that belong together are sent together or not at all."""
    return [c for c in changes if not set(c["settings"]) & set(locked)]


async def make_preview(uow, system_b: SystemBClient, cache: TelemetryCacheReader, device, site, family: str, goal: str,
                       save_for_peak: bool, values: Dict[str, Any], today: Optional[str] = None,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """Collect what a plan needs, and make it."""
    devices = await uow.devices.get_by_site_id(device.site_id)
    writes = (await system_b.get_setting_changes(device.id, limit=1))["last_writes"]
    return await preview(
        device=device, site=site, site_inverters=sum(d.device_type == DeviceType.INVERTER for d in devices),
        family=family, goal=goal, save_for_peak=save_for_peak, values=values,
        stored=await uow.inverter_goals.get(device.id), last_writes={w["key"]: w for w in writes},
        telemetry=await cache.get_telemetry(device.serial_number),
        prediction=await OutagePredictionService(DatabaseManager.get_session_factory()).predict(device.site_id),
        system_b=system_b, demand=await site_demand_service.current(uow, system_b, site),
        peak=peak_hours(await site_demand_service.billing_settings(uow, site)),
        today=None if today == "pause" else today, now=now)


# ---- the comparison ----------------------------------------------------------------

def compare(plan: Dict[str, Any], how: str, real: Dict[str, List[Optional[float]]], cuts: List[List[float]],
            demand_kw: Optional[float]) -> Dict[str, Any]:
    """
    The day as planned and as it was, over the hours that both have.  ``real``
    holds 24 hourly averages from 06:00: load, pv, grid (kW, import positive), soc.
    """
    planned = [i for i in range(24) if plan["load"][i] is not None]
    hours = [i for i in planned if real["load"][i] is not None]
    result = {"complete": len(hours) >= .75 * len(planned), "hours": len(hours), "of": len(planned), **real,
              "cuts": cuts}
    socs = [i for i in hours if real["soc"][i] is not None]
    if not hours or not socs:
        return {**result, "complete": False}

    def figures(source, demand) -> Dict[str, Any]:
        used, sun, bought = (sum(max(0.0, source[k][i] or 0) for i in hours) for k in ("load", "pv", "grid"))
        return {
            "own": own_share(used, bought, 0, source["soc"][socs[0]], source["soc"][socs[-1]], plan["battery_kwh"]),
            "load": round(used, 1), "pv": round(sun, 1), "bought": round(bought, 1),
            "low": round(min(source["soc"][i] for i in socs)),
            "demand": None if demand is None else round(demand, 1),
        }

    result["expected"], result["actual"] = figures(plan, plan["demand_kw"]), figures(real, demand_kw)
    used, sun = (sum(real[k][i] or 0 for i in hours) for k in ("load", "pv"))
    result["off"] = {
        "load": round(100 * sum(abs(real["load"][i] - plan["load"][i]) for i in hours) / used) if used > .5 else None,
        "pv": round(100 * abs(sum(plan["pv"][i] for i in hours) - sun) / sun) if sun > .5 else None,
    }
    result["with_plan"] = None
    if how == "suggested" and result["complete"]:
        # The same day, had the plan been sent
        def quarter_hours(key: str) -> List[float]:
            hour = [real[key][i] if real[key][i] is not None else plan[key][i] or 0.0 for i in range(24)]
            return [max(0.0, hour[(i // 4) % 24]) for i in range(SLOTS)]

        load, begin = quarter_hours("load"), int((plan["start"] - DAY_START) / STEP)
        home = Home(soc=real["soc"][socs[0]], battery_kwh=plan["battery_kwh"], load=load, pv=quarter_hours("pv"),
                    pv_low=[], outages=[tuple(c) for c in cuts], start=plan["start"], limit_kw=plan["limit_kw"],
                    export_kw=plan["export_kw"], battery_kw=plan["battery_kw"])
        day, n = replay(home, plan["setup"]), 96 - begin
        result["with_plan"] = own_share(
            sum(load[begin:96]) * STEP, sum(day.grid_in[:n]) * STEP, day.missing, day.soc0, day.soc[n - 1],
            plan["battery_kwh"])
    return result


async def _really(system_b: SystemBClient, device_id: UUID, start: datetime) -> Dict[str, List[Optional[float]]]:
    raw = await system_b.get_hourly_averages(
        device_id, [*LOAD_METRICS, *PV_METRICS, *GRID_METRICS, *SOC_METRICS],
        start.astimezone(timezone.utc), (start + timedelta(hours=24)).astimezone(timezone.utc))
    load, pv = home_and_solar(raw, start.tzinfo)

    def hourly(points, factor=1.0) -> List[Optional[float]]:
        out: List[Optional[float]] = [None] * 24
        for t, value in points:
            i = int((t - start).total_seconds() // 3600)
            if 0 <= i < 24:
                out[i] = round(value * factor, 3)
        return out

    def first(names) -> List[Tuple[datetime, float]]:
        return list(next((raw[n] for n in names if raw.get(n)), {}).items())

    return {"load": hourly(load), "pv": hourly(pv), "grid": hourly(first(GRID_METRICS), .001),
            "soc": hourly(first(SOC_METRICS))}


def cuts_of_day(outages, start: datetime, now: datetime) -> List[List[float]]:
    """Power cuts as hours of the planning day, 6 to 30."""
    cuts = []
    for o in outages:
        a, b = ((t - start).total_seconds() / 3600 + DAY_START for t in (o.started_at, o.ended_at or now))
        if b > DAY_START and a < 30:
            cuts.append([round(max(a, DAY_START), 2), round(min(b, 30), 2)])
    return sorted(cuts)


# ---- one inverter ------------------------------------------------------------------

class InverterDay:
    """Looks after one inverter.  Has a database session of its own."""

    def __init__(self, uow, system_b: SystemBClient, cache: TelemetryCacheReader, now: Optional[datetime] = None):
        self.uow, self.system_b, self.cache = uow, system_b, cache
        self.now = now or datetime.now(timezone.utc)

    async def check(self, device_id: UUID) -> None:
        self.device = await self.uow.devices.get_by_id(device_id)
        self.family = gs.family_of(self.device.manufacturer)
        if self.family is None:
            return
        self.site = await self.uow.sites.get_by_id(self.device.site_id)
        self.local = self.now.astimezone(zone_of(self.site))
        self.day = day_of(self.local)
        self.hour = (self.local - day_start(self.day, self.local.tzinfo)).total_seconds() / 3600 + DAY_START

        if self.hour >= DAY_START + SUMMARY_READY.total_seconds() / 3600:
            for row in await self.uow.inverter_goals.unfinished(device_id, self.day):
                await self._finish(row)

        self.stored = await self.uow.inverter_goals.get(device_id)
        if self.stored and self.stored.retry_at and self.now < self.stored.retry_at:
            return
        self.live = await self.cache.get_telemetry(self.device.serial_number)
        if not self.live or not self._fresh():
            return
        await self._end_today()

        row = await self.uow.inverter_goals.day(device_id, self.day)
        reason = await self._reason(row)
        if reason:
            await self._plan(row, reason)
        elif row and self._automatic():
            await self._guard_demand(row)
        await self.uow.commit()

    def _fresh(self) -> bool:
        try:
            return (self.now - datetime.fromisoformat(self.live["timestamp"])).total_seconds() <= 600
        except (KeyError, TypeError, ValueError):
            return False

    def _automatic(self) -> bool:
        s = self.stored
        return bool(s and s.goal and s.automatic and s.today_now(self.now) != "pause" and self._may_send())

    def _may_send(self) -> bool:
        return get_settings().may_send_goal(self.family, self.device.serial_number)

    async def _log(self, text: str, kind: str = "info") -> None:
        await self.uow.inverter_goals.log(self.device.id, self.day, self.now, text, kind)

    async def _later(self) -> None:
        """Leave the inverter alone for a while."""
        if self.stored is None:
            self.stored = InverterGoalModel(
                device_id=self.device.id, save_for_peak=False, updated_at=self.now, baseline={}, released={})
            self.uow.inverter_goals.add(self.stored)
        self.stored.retry_at = self.now + RETRY
        await self.uow.commit()

    async def _person(self, user_id: Optional[UUID]):
        """Who the system acts for; None when that person may no longer change this inverter."""
        user = await self.uow.users.get_by_id(user_id) if user_id else None
        org = await self.uow.organizations.get_by_id(self.device.organization_id)
        return user if user and user.is_active and org and org.can_manage_devices(user.id) else None

    # ---- yesterday

    async def _finish(self, row: GoalDayModel) -> None:
        start = day_start(row.day, self.local.tzinfo)
        real = await _really(self.system_b, row.device_id, start)
        outages = await self.uow.grid_outages.get_recent(self.site.id, days=(self.day - row.day).days + 2)
        active = await self.uow.grid_outages.get_active_outage(self.site.id)
        cuts = cuts_of_day([*outages, *([active] if active else [])], start, self.now)
        begin = start + timedelta(hours=row.plan["start"] - DAY_START)
        demand = await self.system_b.get_import_demand(
            self.site.id, begin.astimezone(timezone.utc), (start + timedelta(hours=24)).astimezone(timezone.utc))
        row.result = compare(row.plan, row.how, real, cuts, demand["demand_kw"])
        off = row.result.get("off") or {}
        parts = [f"{name} {off[k]}% off" for k, name in (("load", "home use was"), ("pv", "the sun was")) if off.get(k) is not None]
        await self.uow.inverter_goals.log(
            row.device_id, row.day, self.now,
            f"Checked the day: {' and '.join(parts)}." if parts else "Checked the day. There were not enough readings to compare.")
        await self.uow.commit()

    # ---- "just for today"

    async def _end_today(self) -> None:
        s = self.stored
        if s is None:
            return
        if s.today and not s.today_now(self.now):
            s.today = s.today_until = None
        if s.today or not s.today_restore:
            return
        # Over, or taken back.  In automatic mode the next plan puts things right.
        person = await self._person(s.updated_by)
        if s.automatic or person is None or not self._may_send():
            s.today_restore = {}
            await self.uow.commit()
            return
        writes = {w["key"]: w for w in (await self.system_b.get_setting_changes(self.device.id, limit=1))["last_writes"]}
        # Not what a person set in the meantime
        back = {k: v for k, v in s.today_restore.items()
                if ((writes.get(k) or {}).get("params") or {}).get("source") == "goal" and not gs.same(writes[k]["value"], v)}
        if back:
            done = await save_settings(self.system_b, self.device, back, person, source="goal",
                                       goal=GOALS.get(s.goal, ""), reason="“Just for today” ended")
            if done["failed"]:
                s.today_restore = {k: v for k, v in back.items() if k in done["failed"]}
                await self._log("“Just for today” ended, but the inverter did not take back all of its settings. "
                                "Trying again in 30 minutes.", "problem")
                await self._later()
                return
            await self._log("“Just for today” ended. The inverter has the settings it had before.", "sent")
        s.today_restore = {}
        await self.uow.commit()

    # ---- today

    async def _reason(self, row: Optional[GoalDayModel]) -> Optional[str]:
        """Why a new plan is needed now, if it is."""
        s = self.stored
        if row is None:
            return "morning"
        latest, today = row.latest, s.today_now(self.now) if s else None
        if row.goal != (s and s.goal or "self") or latest["save_for_peak"] != bool(s and s.save_for_peak):
            return "goal"
        if latest["today"] != (None if today == "pause" else today):
            return "today"
        if self._automatic() and (row.how == "suggested" or (s.automatic_at and s.automatic_at > row.planned_at)):
            return "automatic"
        if self.now - row.planned_at < PAUSE or row.updates >= MAX_PLANS:
            return None
        if await self.uow.grid_outages.get_active_outage(self.site.id):
            return None
        wait = STEADY_GRID + timedelta(minutes=self.device.id.int % 4)      # not all at the same moment
        for outage in await self.uow.grid_outages.get_recent(self.site.id, days=1):
            if outage.ended_at > row.planned_at:
                return "outage" if self.now - outage.ended_at >= wait else None
        if row.how == "suggested":
            return None
        if self.family == gs.SENERGY and self._automatic() and any(
                latest["start"] < h <= self.hour for h, _ in latest["steps"]):
            return "step"           # Powdrive holds the steps of the night itself
        i = int((self.hour - latest["start"]) / STEP)
        soc = float((self.live.get("battery") or {}).get("soc_pct") or 0)
        if not soc or not 0 <= i < len(latest["level"]) or abs(latest["level"][i] - soc) <= OFF_PLAN:
            row.off_plan_since = None
        elif row.off_plan_since is None:
            row.off_plan_since = self.now
        elif self.now - row.off_plan_since >= OFF_PLAN_FOR:
            return "off"
        return None

    async def _settings(self, row: Optional[GoalDayModel]) -> Optional[Dict[str, Any]]:
        """What the inverter holds: read once a day, and before every plan that will be sent."""
        if row is None or self._automatic():
            # No database transaction is kept open while waiting for the inverter
            await self.uow.commit()
            found = await read_settings(self.system_b, self.device, gs.keys_to_read(self.family))
            return found and {**found, "at": self.now.isoformat()}
        known, at = row.settings, datetime.fromisoformat(row.settings["at"])
        writes = (await self.system_b.get_setting_changes(self.device.id, limit=1))["last_writes"]
        newer = {w["key"]: w["value"] for w in writes
                 if w["confirmed"] and w["key"] in known["values"] and datetime.fromisoformat(w["at"]) > at}
        return {**known, "values": {**known["values"], **newer}}

    async def _plan(self, row: Optional[GoalDayModel], reason: str) -> None:
        s = self.stored
        goal, today = s and s.goal or "self", s.today_now(self.now) if s else None
        held = await self._settings(row)
        if held is None:
            if row:
                await self._log("The inverter did not answer, so nothing was planned or sent. Trying again in 30 minutes.", "problem")
            return await self._later()
        try:
            plan = await make_preview(
                self.uow, self.system_b, self.cache, self.device, self.site, self.family, goal,
                bool(s and s.save_for_peak), held["values"], today, self.local)
        except GoalError as e:
            logger.info("No plan for inverter %s: %s", self.device.id, e)
            return await self._later()

        record = {**plan["expected"], "save_for_peak": plan["save_for_peak"], "today": plan["today"],
                  "planned_at": plan["planned_at"], "headline": plan["headline"], "protection": plan["level"],
                  "timeline": plan["timeline"], "why": plan["why"], "notes": plan["notes"], "facts": plan["facts"],
                  "fixed": [f["group"] for f in plan["fixed"]]}
        rest = [i for i in range(24) if record["load"][i] is not None]
        sun, use = (round(sum(record[k][i] for i in rest)) for k in ("pv", "load"))
        cuts = ", ".join(f"{clock(a)} to {clock(b)}" for a, b in record["outages"])
        text = {
            "morning": "Made the plan", "goal": "The goal changed, so a new plan was made",
            "today": "“Just for today” changed, so a new plan was made",
            "automatic": "Automatic planning started, so a new plan was made",
            "outage": "The grid is back, so a new plan was made", "step": "The next step of the night",
            "off": f"The battery was more than {OFF_PLAN}% away from the plan for 30 minutes, so a new plan was made",
        }[reason] + (f": about {sun} kWh of sun and {use} kWh of home use still to come, "
                     + (f"a power cut expected {cuts}." if cuts else "no power cut expected."))
        if row is None:
            row = GoalDayModel(
                device_id=self.device.id, day=self.day, goal=goal, how="suggested", planned_at=self.now, plan=record,
                latest=record, settings=held, events=[], writes={}, updates=0)
            self.uow.inverter_goals.add(row)
        else:
            if reason == "goal":
                row.goal, row.plan = goal, record       # compared with the goal that counts
            row.latest, row.settings, row.planned_at, row.off_plan_since = record, held, self.now, None
            row.updates += 1
        await self.uow.commit()
        await self._log(text)
        await self.uow.commit()
        if self._automatic():
            await self._send(row, plan, held)
        elif reason == "morning" and today == "pause":
            await self._log("Automation is paused, so nothing was sent.")

    async def _send(self, row: GoalDayModel, plan: Dict[str, Any], held: Dict[str, Any]) -> None:
        person = await self._person(self.stored.automatic_by)
        if person is None:
            self.stored.automatic = False
            return await self._log("Automatic planning was switched off: the person who allowed it can no longer "
                                   "change this inverter.", "problem")
        changes = [c for c in sendable(plan["changes"], held["read_only"])
                   if all(row.writes.get(k, 0) < MAX_WRITES for k in c["settings"])]
        settings = {k: v for c in changes for k, v in c["settings"].items()}
        # Someone may have pressed pause while the plan was made
        await self.uow._session.refresh(self.stored)
        if not self._automatic() or self.stored.goal != row.goal:
            return
        row.how = "safe" if plan["today"] == "safe" else "automatic"
        if not settings:
            return await self._log("The inverter already holds this plan. Nothing was sent.")
        await self._save(row, settings, person, " ".join(c["text"] for c in changes), plan["reason"])

    async def _save(self, row: GoalDayModel, settings: Dict[str, Any], person, text: str, reason: str) -> None:
        await self.uow.commit()
        done = await save_settings(self.system_b, self.device, settings, person,
                                   source="goal", goal=GOALS[row.goal], reason=reason, automatic=True)
        row.writes = {**row.writes, **{k: row.writes.get(k, 0) + 1 for k in settings}}
        before = row.settings["values"]
        self.stored.baseline = {**{k: before[k] for k in done["saved"] if k in before}, **self.stored.baseline}
        row.settings = {**row.settings, "values": {**before, **done["saved"]}}
        n = len(done["saved"])
        if n:
            await self._log(f"Sent to the inverter and checked: {text}", "sent")
        if done["failed"]:
            await self._log(f"{len(done['failed'])} of {len(settings)} settings were not saved, also not on the second "
                            "try. Trying again in 30 minutes.", "problem")
            row.planned_at = datetime.fromtimestamp(0, timezone.utc)
            row.how = row.how if n else "suggested"
            await self._later()
        await self.uow.commit()

    async def _guard_demand(self, row: GoalDayModel) -> None:
        """Slow the grid charging before the highest demand of the bill goes up."""
        latest, key = row.latest, GRID_CHARGE_POWER.get(self.family)
        values = row.settings["values"]
        soc = float((self.live.get("battery") or {}).get("soc_pct") or 0)
        charging = any(a <= self.hour < b and soc < level for a, b, level, _ in latest["setup"]["windows"])
        if (not charging or key not in values or key in row.settings["read_only"]
                or any(key in gs.GROUPS[self.family][g] for g in latest["fixed"])       # set by a person
                or (row.slowed_at and self.now - row.slowed_at < PAUSE)):
            return
        found = await self.system_b.get_import_demand(self.site.id, self.now - timedelta(minutes=40), self.now)
        over = (found["demand_kw"] or 0) - latest["guard_kw"]
        volts = 1 if self.family == gs.SENERGY else float((self.live.get("battery") or {}).get("voltage_v") or 51.2)
        now_w = float(values[key]) * volts
        target_w = max(200, now_w - over * 1100 / latest["share"])
        value = int(target_w // 100 * 100) if volts == 1 else max(1, math.floor(target_w / volts))
        if over <= .05 or value >= float(values[key]):
            return
        person = await self._person(self.stored.automatic_by)
        if person:
            row.slowed_at = self.now
            await self._save(
                row, {key: value}, person,
                f"Grid charging slowed to {value * volts / 1000:.1f} kW, because the home uses more than expected.",
                f"The last 30 minutes averaged {found['demand_kw']:.1f} kW, above {latest['guard_kw']:.1f} kW")


async def check_all_inverters() -> None:
    """The job.  An inverter that is slow or fails does not stop the others."""
    from ...infrastructure.external.system_b_client import get_system_b_client
    async with get_unit_of_work() as uow:
        inverters = await uow.inverter_goals.inverters()
    limit, cache = asyncio.Semaphore(AT_ONCE), TelemetryCacheReader()

    async def one(device_id: UUID) -> None:
        async with limit:
            try:
                async with get_unit_of_work() as uow:
                    await InverterDay(uow, get_system_b_client(), cache).check(device_id)
            except SystemBClientError as e:
                logger.warning("Goal day of inverter %s: %s", device_id, e)
            except Exception as e:
                logger.error("Goal day of inverter %s failed: %s", device_id, e, exc_info=True)

    await asyncio.gather(*(one(i) for i in inverters))


# ---- what was learned ----------------------------------------------------------------

async def learned(uow, system_b: SystemBClient, device, site, now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the predictions are made from.  Lists start with Monday and with midnight."""
    now = (now or datetime.now(timezone.utc)).astimezone(zone_of(site))
    share = max(1, sum(d.device_type == DeviceType.INVERTER for d in await uow.devices.get_by_site_id(site.id)))
    config = site.configuration
    pv_kw = float(config.system_capacity_kw) / share if config else 5.0
    load, pv = await read_history(system_b, device.id, now)
    profile, assumed = profile_from(load, pv, pv_kw, TYPICAL_KWH / share), _typical(pv_kw, TYPICAL_KWH / share)
    days = {t.date() for t, _ in load}
    cuts = []
    for weekday in range(7):
        slots = await uow.grid_outages.get_pattern_by_hour_slot(site.id, weekday)
        cuts.append([{"start": s["slot_start"], "end": s["slot_end"], "seen": s["hit_count"], "of": s["day_count"]}
                     for s in slots if s["hit_count"]])
    return {
        "days": len(days), "weekdays": [sum(d.weekday() == w for d in days) for w in range(7)],
        "by_weekday": profile.days >= 14, "used": profile.days >= 3,
        "models": profile.models, "errors": profile.errors, "spare": profile.spare,
        "load_kw": [[round(x, 3) for x in w] for w in profile.load],
        "assumed_kw": [round(x, 3) for x in assumed.load[0]],
        "pv_kwh": round(sum(profile.pv), 1), "pv_low_kwh": round(sum(profile.pv_low), 1), "cuts": cuts,
    }
