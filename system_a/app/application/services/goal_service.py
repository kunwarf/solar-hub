"""
Collects what is known about a home and makes the plan for its inverter.
"""
import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError
from . import goal_settings as gs
from .goal_planner import DAY_START, FOREVER, GOALS, HORIZON, SLOTS, STEP, Home, clock, hour_of, make_plan, timeline

logger = logging.getLogger(__name__)

HISTORY_DAYS = 14
MIN_DAYS = 3                # below this a typical day is used
SUGGESTION_DAYS = 14
STALE_AFTER = 600           # seconds; the plan needs the battery level of now
# Load as the dashboards show it, or as Voltronic reports it; solar as a total, or per input.
LOAD_METRICS = ("load_w", "load_power_w")
PV_METRICS = ("pv_total_w", "pv1_power_w", "pv2_power_w", "pv3_power_w", "pv4_power_w")
TYPICAL_KWH = 24.0          # use per day, until there is history


class GoalError(Exception):
    """The plan cannot be made; the message is for the owner."""


@dataclass
class DayProfile:
    """Average kW for each hour of the day."""
    load: List[float]
    pv: List[float]
    pv_low: List[float]
    days: int


def _typical(pv_kw: float, kwh: float) -> DayProfile:
    use = [.55 + (.5 if 6 <= h < 9 else 0) + (.55 if 11 <= h < 17 else 0) + (1.25 if 18 <= h < 23 else 0)
           for h in range(24)]
    load = [x * kwh / sum(use) for x in use]
    pv = [pv_kw * .8 * math.sin(math.pi * (h + .5 - 6) / 12.5) ** 1.3 * .6 if 6 <= h < 18 else 0.0 for h in range(24)]
    return DayProfile(load, pv, [x * .5 for x in pv], 0)


def profile_from(load: List[Tuple[datetime, float]], pv: List[Tuple[datetime, float]], pv_kw: float,
                 kwh: float = TYPICAL_KWH) -> DayProfile:
    """
    The typical day from hourly averages in kW (local time).  Solar of a poor
    day is what three out of four days reach.
    """
    typical = _typical(pv_kw, kwh)
    days = len({t.date() for t, _ in load})
    if days < MIN_DAYS:
        return typical

    def by_hour(rows, pick, default):
        hours: Dict[int, List[float]] = {}
        for t, value in rows:
            hours.setdefault(t.hour, []).append(max(0.0, value))
        return [pick(hours[h]) if len(hours.get(h, [])) >= MIN_DAYS else default[h] for h in range(24)]

    expected = by_hour(pv, median, typical.pv)
    low = by_hour(pv, lambda v: sorted(v)[(len(v) - 1) // 4], typical.pv_low)
    return DayProfile(by_hour(load, median, typical.load), expected,
                      [min(a, b * .75) for a, b in zip(low, expected)], min(days, HISTORY_DAYS))


async def read_profile(system_b: SystemBClient, device_id: UUID, now: datetime, pv_kw: float, kwh: float) -> DayProfile:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    try:
        hours = await system_b.get_hourly_averages(
            device_id, [*LOAD_METRICS, *PV_METRICS],
            (today - timedelta(days=HISTORY_DAYS)).astimezone(timezone.utc), today.astimezone(timezone.utc))
    except SystemBClientError as e:
        logger.warning("No history for the goal plan of %s: %s", device_id, e)
        hours = {}

    def kw(watts: Dict[datetime, float]) -> List[Tuple[datetime, float]]:
        return [(t.astimezone(now.tzinfo), w / 1000) for t, w in sorted(watts.items())]

    load = next((hours[m] for m in LOAD_METRICS if hours.get(m)), {})
    strings: Dict[datetime, float] = {}
    for metric in PV_METRICS[1:]:
        for t, watts in hours.get(metric, {}).items():
            strings[t] = strings.get(t, 0) + watts
    pv = {**strings, **hours.get(PV_METRICS[0], {})}
    return profile_from(kw(load), kw(pv), pv_kw, kwh)


def expected_outages(prediction, start: float) -> List[Tuple[float, float]]:
    """Today's likely outages as hours of the planning day."""
    spans: List[Tuple[float, float]] = []
    for p in sorted(prediction.predictions, key=lambda p: p.start_hour_pkt) if prediction else []:
        for day in (0, 24):
            a, b = max(p.start_hour_pkt + day, start), min(p.end_hour_pkt + day, 30)
            if b > a:
                spans.append((a, b))
    spans.sort()
    joined: List[Tuple[float, float]] = []
    for a, b in spans:
        if joined and a <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
        else:
            joined.append((a, b))
    return joined


def _duration(hours: float) -> str:
    if hours < 1:
        return f"{round(hours * 60)} minutes"
    whole, minutes = int(hours), round(hours % 1 * 60)
    return f"{whole} h {minutes} min" if minutes else "1 hour" if whole == 1 else f"{whole} hours"


def _lasts(hours: float) -> str:
    return "until the sun returns" if hours >= FOREVER else _duration(hours)


def _own_share(day, home: Home) -> int:
    """
    How much of what the home uses from now on does not come from the grid.
    Grid energy that is still in the battery at the end was not used yet.
    """
    used = sum(home.load[day.begin:]) * STEP
    kept = max(0.0, (day.soc[-1] - day.soc0) / 100 * home.battery_kwh)
    return round(100 * min(1.0, max(0.0, 1 - (max(0.0, day.bought - kept) + day.missing) / used)))


async def preview(
    *, device, site, site_inverters: int, family: str, goal: str, save_for_peak: bool,
    values: Dict[str, Any], stored, last_writes: Dict[str, Dict[str, Any]],
    telemetry: Optional[Dict[str, Any]], prediction, system_b: SystemBClient,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """The plan for the rest of today, in words and as settings.  Sends nothing."""
    now = now or datetime.now(ZoneInfo(site.timezone or "Asia/Karachi"))
    config, share = site.configuration, max(1, site_inverters)

    battery, raw = (telemetry or {}).get("battery") or {}, (telemetry or {}).get("raw") or {}
    try:
        age = (now - datetime.fromisoformat(telemetry["timestamp"])).total_seconds()
    except (TypeError, KeyError, ValueError):
        age = None
    if age is None or age > STALE_AFTER:
        raise GoalError("The inverter has not reported for more than 10 minutes. A plan needs its battery level.")
    soc = float(battery.get("soc_pct") or raw.get("battery_capacity_pct") or 0)
    if soc <= 0:
        raise GoalError("The inverter does not report a battery level, so no plan can be made.")
    volts = float(battery.get("voltage_v") or 0)
    if volts < 10:
        volts = 51.2

    inverter_kw = float(config.inverter_capacity_kw) if config else 0
    rated = float(raw.get("rated_power_w") or 0) / 1000
    inverter_kw = inverter_kw or rated or 5.0
    current = gs.Current(
        family, values, volts, int(inverter_kw * 1000), dict(stored.baseline) if stored else {})
    amp_hours = current.number({gs.SENERGY: "battery_ah_ah_", gs.POWDRIVE: "battery_capacity_ah"}.get(family, ""), 0)
    battery_kwh = (float(config.battery_capacity_kwh) / share if config and config.battery_capacity_kwh
                   else amp_hours * volts / 1000)
    if battery_kwh < .5:
        raise GoalError("The battery size is not known. Add it to the site, then look at the plan again.")

    fixed = gs.fixed_groups(family, values, last_writes, dict(stored.released) if stored else {})
    current.fixed = set(fixed)
    limit_w = (int(float(config.sanctioned_load_kw) * 1000 / share) if config and config.sanctioned_load_kw else None)
    limit_kw = limit_w / 1000 if limit_w else inverter_kw
    net_metering = bool(config and config.net_metering_enabled)
    if family == gs.VOLTRONIC:
        export_kw = 0.0
    elif "export" in fixed or not (goal == "sell" or current.sells_now):
        export_kw = min(current.export_w / 1000, limit_kw) if current.sells_now else 0.0
    elif goal == "sell" or net_metering:
        export_kw = min(limit_kw, inverter_kw)
    else:
        export_kw = min(current.export_w / 1000, limit_kw)

    profile = await read_profile(
        system_b, device.id, now, float(config.system_capacity_kw) / share if config else inverter_kw,
        TYPICAL_KWH / share)

    start = now.hour + now.minute // 15 * .25
    if start < DAY_START:
        start += 24
    hours = [hour_of(i) for i in range(SLOTS)]
    home = Home(
        soc=soc, battery_kwh=battery_kwh, start=start,
        load=[max(.05, profile.load[int(t) % 24]) for t in hours],
        pv=[(profile.pv if t < 30 else profile.pv_low)[int(t) % 24] for t in hours],
        pv_low=[profile.pv_low[int(t) % 24] for t in hours],
        outages=expected_outages(prediction, start),
        limit_kw=limit_kw, export_kw=export_kw, battery_kw=inverter_kw,
    )
    plan = await asyncio.to_thread(make_plan, home, goal, save_for_peak, current.limits(start))

    # What has to change on the inverter.
    changes, unread = [], []
    for item in gs.wanted(plan, current, limit_w, net_metering or goal == "sell"):
        if any(k not in values for k in item["settings"]):
            unread.append(item["text"])      # settings of a group belong together: all or none
            continue
        settings = {k: v for k, v in item["settings"].items() if not gs.same(values[k], v)}
        mine = all(((last_writes.get(k) or {}).get("params") or {}).get("goal") == GOALS[goal] for k in settings)
        if settings and not (mine and all(gs.close(k, values[k], v) for k, v in settings.items())):
            changes.append({**item, "settings": settings})

    hours_left, worst_at = plan.weakest
    fails = "now" if worst_at <= start else f"around {clock(worst_at)}"
    if plan.day.missing > .05:
        level = "bad"
        headline = f"The expected outage needs {plan.day.missing:.1f} kWh more than the battery can give"
    elif hours_left >= FOREVER:
        level, headline = "good", "Your home is protected until the sun returns"
    elif hours_left < .25:
        level = "warn"
        headline = f"If the grid fails {fails}, the battery has nothing left to give"
    else:
        level = "warn"
        headline = f"If the grid fails {fails}, the battery lasts {_duration(hours_left)}"

    notes = []
    if profile.days < SUGGESTION_DAYS:
        notes.append("Still learning this home. " + (
            f"The plan uses {profile.days} days of history." if profile.days else
            "Until there are 3 days of history, the plan uses a typical day."))
    more = plan.day.bought - plan.without.bought
    if more > .5 and hours_left > 0:
        notes.append(f"Being ready for an outage takes about {more:.0f} kWh more from the grid until tomorrow. "
                     "The battery is kept instead of used up in the evening.")
    if limit_w is None and family != gs.VOLTRONIC:
        notes.append("The sanctioned load of this site is not known, so the export limit stays as it is.")
    if goal == "sell" and not net_metering:
        notes.append("This site is not marked as net metered. Sell to the grid only if your connection allows it.")
    if family == gs.VOLTRONIC:
        notes.append("This inverter has no schedule of its own. Charging from the grid at set times and keeping "
                     "battery for an outage come with automatic planning, which runs from our server.")
    elif not current.can_schedule:
        notes.append("The battery is controlled by voltage, not by percentage. The plan cannot set a level to keep "
                     "until “Battery is controlled by” is set to Capacity.")
    if unread:
        notes.append("Not all settings could be read, so these parts are left out: " + " ".join(unread))
    if share > 1:
        notes.append(f"This site has {share} inverters. Each plan uses an equal share of the sanctioned load.")

    battery_now = f"Battery {soc:.0f}%"
    outage = (f"outage expected {clock(home.outages[0][0])} to {clock(home.outages[0][1])}" if home.outages
              else "no outage expected")
    sun_kwh = sum(home.pv[i] for i in range(plan.day.begin, min(SLOTS, 96))) * .25
    return {
        "goal": goal, "goal_name": GOALS[goal], "save_for_peak": save_for_peak,
        "planned_at": now.isoformat(), "level": level, "headline": headline,
        "battery_soc": soc, "now_lasts": _lasts(plan.hours_now),
        "weakest_at": None if hours_left >= FOREVER else clock(worst_at),
        "timeline": timeline(home, plan),
        "facts": {
            "self_sufficiency": _own_share(plan.day, home), "bought_kwh": round(plan.day.bought, 1),
            "unused_kwh": round(plan.day.unused, 1),
            "without": {"self_sufficiency": _own_share(plan.without, home),
                        "bought_kwh": round(plan.without.bought, 1), "unused_kwh": round(plan.without.unused, 1)},
        },
        "why": plan.why, "notes": notes, "changes": changes,
        "fixed": [{"group": g, "keys": [x["key"] for x in items],
                   "by": "device" if any(x["by"] == "device" for x in items) else "user"}
                  for g, items in fixed.items()],
        "reason": f"{battery_now}, about {sun_kwh:.0f} kWh of sun still expected, {outage}",
    }
