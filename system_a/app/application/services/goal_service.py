"""
Collects what is known about a home and makes the plan for its inverter.
"""
import asyncio
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError
from . import forecast
from . import goal_settings as gs
from .goal_planner import AWAY_USE, DAY_START, FOREVER, GOALS, HORIZON, MIN_BILLED, PEAK, SLOTS, STEP, Home, clock, hour_of, make_plan, stored_setup, timeline, with_fast_charging

logger = logging.getLogger(__name__)

HISTORY_DAYS = 14           # solar changes with the season
PV_DAYS = 28                # the older half only to test the models
LOAD_DAYS = 56              # eight of each weekday
MIN_DAYS = 3                # below this a typical day is used
SUGGESTION_DAYS = 14
STALE_AFTER = 600           # seconds; the plan needs the battery level of now
# Load as the dashboards show it, or as Voltronic reports it; solar as a total, or per input.
# The later one counts where both are stored. Senergy: load_w is only the main output,
# total_load_w also has the backup output, where the whole home can be connected.
LOAD_METRICS = ("load_power_w", "load_w", "total_load_w")
PV_METRICS = ("pv_total_w", "pv1_power_w", "pv2_power_w", "pv3_power_w", "pv4_power_w")
# Senergy can run a home without showing it on an output. What came from sun, grid (import positive)
# and battery (discharge positive) is the use then; on an inverter that shows it, it is within a few %.
BALANCE_METRICS = ("grid_w", "battery_w")
TYPICAL_KWH = 24.0          # use per day, until there is history


class GoalError(Exception):
    """The plan cannot be made; the message is for the owner."""


@dataclass
class DayProfile:
    """Average kW for each hour of the day; the home use for each weekday (Monday first)."""
    load: List[List[float]]
    pv: List[float]
    pv_low: List[float]
    days: int
    spare: float = forecast.SPARE                   # more than predicted, to have enough for the night
    models: Dict[str, str] = field(default_factory=lambda: {"load": "average", "pv": "average"})
    errors: Dict[str, Dict[str, int]] = field(default_factory=dict)     # of each model, in %


def _typical(pv_kw: float, kwh: float) -> DayProfile:
    use = [.55 + (.5 if 6 <= h < 9 else 0) + (.55 if 11 <= h < 17 else 0) + (1.25 if 18 <= h < 23 else 0)
           for h in range(24)]
    load = [x * kwh / sum(use) for x in use]
    pv = [pv_kw * .8 * math.sin(math.pi * (h + .5 - 6) / 12.5) ** 1.3 * .6 if 6 <= h < 18 else 0.0 for h in range(24)]
    return DayProfile([load] * 7, pv, [x * .5 for x in pv], 0)


def profile_from(load: List[Tuple[datetime, float]], pv: List[Tuple[datetime, float]], pv_kw: float,
                 kwh: float = TYPICAL_KWH) -> DayProfile:
    """
    The next days from hourly averages in kW (local time), with the model that
    was closest for this home, see forecast.py.
    """
    typical = _typical(pv_kw, kwh)
    used, sun = forecast.by_day(load), forecast.by_day(pv)
    days = len(used)
    if days < MIN_DAYS:
        return typical
    today = max(used) + timedelta(days=1)
    recent = {d: v for d, v in sun.items() if d >= today - timedelta(days=HISTORY_DAYS)}

    def known(curve, history, default) -> List[float]:
        """An hour with too few readings keeps the typical value."""
        enough = [sum(v[h] is not None for v in history.values()) >= MIN_DAYS for h in range(24)]
        return [curve[h] if curve and enough[h] else default[h] for h in range(24)]

    load_model, load_errors, tests = forecast.choose(forecast.LOAD_MODELS, used, LOAD_DAYS)
    pv_model, pv_errors, _ = forecast.choose(forecast.SOLAR_MODELS, sun, HISTORY_DAYS)
    ahead = {d.weekday(): known(forecast.LOAD_MODELS[load_model](used, d), used, typical.load[0])
             for d in (today + timedelta(days=n) for n in range(7))}
    expected = known(forecast.SOLAR_MODELS[pv_model](recent, today) if recent else None, recent, typical.pv)
    # Solar of a poor day is what three out of four days reach
    low = known([sorted(v)[(len(v) - 1) // 4] if (v := [d[h] for d in recent.values() if d[h] is not None]) else 0
                 for h in range(24)], recent, typical.pv_low)
    return DayProfile(
        [ahead[d] for d in range(7)], expected, [min(a, b * .75) for a, b in zip(low, expected)], days,
        forecast.spare_for(tests), {"load": load_model, "pv": pv_model}, {"load": load_errors, "pv": pv_errors})


Hours = List[Tuple[datetime, float]]


async def read_history(system_b: SystemBClient, device_ids: Sequence[UUID], now: datetime,
                       family: Optional[str] = None) -> Tuple[Hours, Hours]:
    """Home use and solar of the past days, as hourly averages in kW and local time, for all these inverters."""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def averages(device_id: UUID, metrics: Tuple[str, ...], days: int):
        return system_b.get_hourly_averages(
            device_id, list(metrics), (today - timedelta(days=days)).astimezone(timezone.utc),
            today.astimezone(timezone.utc))

    async def one(device_id: UUID) -> Tuple[Hours, Hours]:
        if family == gs.SENERGY:
            hours = await averages(device_id, (*LOAD_METRICS, *BALANCE_METRICS, *PV_METRICS), LOAD_DAYS)
        else:
            used, made = await asyncio.gather(
                averages(device_id, LOAD_METRICS, LOAD_DAYS), averages(device_id, PV_METRICS, PV_DAYS))
            hours = {**used, **made}
        load, pv = home_and_solar(hours, now.tzinfo, family)
        return load, [(t, kw) for t, kw in pv if t >= today - timedelta(days=PV_DAYS)]

    try:
        load, pv = zip(*await asyncio.gather(*(one(i) for i in device_ids)))
    except SystemBClientError as e:
        logger.warning("No history for the goal plan of %s: %s", device_ids[0], e)
        return [], []
    return added(load), added(pv)


def added(parts: Sequence[Hours]) -> Hours:
    """The sum of several inverters, for the hours that all of them have."""
    if len(parts) == 1:
        return parts[0]
    hours = [dict(p) for p in parts]
    return [(t, sum(h[t] for h in hours)) for t in sorted(hours[0]) if all(t in h for h in hours)]


def home_and_solar(hours: Dict[str, Dict[datetime, float]], zone, family: Optional[str] = None) -> Tuple[Hours, Hours]:
    def kw(watts: Dict[datetime, float]) -> List[Tuple[datetime, float]]:
        return [(t.astimezone(zone), w / 1000) for t, w in sorted(watts.items())]

    load: Dict[datetime, float] = {}
    for metric in LOAD_METRICS:
        load.update(hours.get(metric, {}))
    strings: Dict[datetime, float] = {}
    for metric in PV_METRICS[1:]:
        for t, watts in hours.get(metric, {}).items():
            strings[t] = strings.get(t, 0) + watts
    pv = {**strings, **hours.get(PV_METRICS[0], {})}
    if family == gs.SENERGY:
        grid, battery = (hours.get(m, {}) for m in BALANCE_METRICS)
        for t in grid.keys() & battery.keys():
            load[t] = max(load.get(t, 0), pv.get(t, 0) + grid[t] + battery[t])
    return kw(load), kw(pv)


async def read_profile(system_b: SystemBClient, device_ids: Sequence[UUID], now: datetime, pv_kw: float, kwh: float,
                       family: Optional[str] = None) -> DayProfile:
    return profile_from(*await read_history(system_b, device_ids, now, family), pv_kw, kwh)


async def sun_so_far(system_b: SystemBClient, device_ids: Sequence[UUID], now: datetime, expected: List[float]) -> float:
    """What to multiply the rest of today's solar with, from what the panels made so far."""
    if not 8 <= now.hour < 18:
        return 1.0
    hour = now.replace(minute=0, second=0, microsecond=0)
    try:
        made = await asyncio.gather(*(system_b.get_hourly_averages(
            i, list(PV_METRICS), hour.replace(hour=DAY_START).astimezone(timezone.utc),
            hour.astimezone(timezone.utc)) for i in device_ids))
    except SystemBClientError:
        return 1.0
    pv = added([home_and_solar(m, now.tzinfo)[1] for m in made])
    return forecast.corrected_by_today(expected, {t.hour: kw for t, kw in pv if t < hour})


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


def peak_hours(billing) -> Optional[Tuple[int, int]]:
    """
    The evening hours with the higher price, from the billing settings of the site; the usual ones without any.
    None when the tariff has no such hours. Energy saved during the day only helps in the evening.
    """
    if billing is None:
        return PEAK
    windows = [(w.start_hour, w.end_hour) for w in billing.tou_config.peak_windows]
    return max(((a, b) for a, b in windows if 12 <= a < b), default=None)


def _duration(hours: float) -> str:
    if hours < 1:
        return f"{round(hours * 60)} minutes"
    whole, minutes = int(hours), round(hours % 1 * 60)
    return f"{whole} h {minutes} min" if minutes else "1 hour" if whole == 1 else f"{whole} hours"


def _lasts(hours: float) -> str:
    return "until the sun returns" if hours >= FOREVER else _duration(hours)


def own_share(used: float, bought: float, missing: float, soc0: float, soc1: float, battery_kwh: float) -> int:
    """
    How much of what the home used (kWh) did not come from the grid.
    Grid energy that is still in the battery at the end was not used yet.
    """
    kept = max(0.0, (soc1 - soc0) / 100 * battery_kwh)
    return round(100 * min(1.0, max(0.0, 1 - (max(0.0, bought - kept) + missing) / used))) if used > 0 else 100


def _own_share(day, home: Home) -> int:
    return own_share(sum(home.load[day.begin:]) * STEP, day.bought, day.missing, day.soc0, day.soc[-1], home.battery_kwh)


def _expected(plan, home: Home, share: int) -> Dict[str, Any]:
    """What is kept of a plan, to compare it with the day later: hourly values from 06:00 to 06:00."""
    begin, day = plan.day.begin, plan.day

    def hourly(at) -> List[Optional[float]]:
        return [round(sum(at(i) for i in range(q, q + 4)) / 4, 3) if q >= begin else None for q in range(0, 96, 4)]

    return {
        "start": home.start, "battery_kwh": round(home.battery_kwh, 2), "share": share,
        "limit_kw": home.limit_kw, "export_kw": home.export_kw, "battery_kw": home.battery_kw,
        "load": hourly(lambda i: home.load[i]), "pv": hourly(lambda i: home.pv[i]),
        "grid": hourly(lambda i: day.grid_in[i - begin]), "soc": hourly(lambda i: day.soc[i - begin]),
        # per quarter hour, to notice when the day leaves the plan
        "level": [round(x, 1) for x in day.soc[:96 - begin]],
        "outages": [list(o) for o in home.outages], "missing": round(day.missing, 2),
        "steps": [list(s) for s in plan.steps], "setup": stored_setup(plan),
        "demand_kw": round(day.demand_kw * share, 2),
        # charging may take the site up to here
        "guard_kw": round(max(plan.ceiling_kw, day.demand_kw) * share, 2),
    }


def _demand(plan, demand: Dict[str, Any], home: Home, share: int, limit_w: Optional[int]) -> Dict[str, Any]:
    """What the plan does to the highest demand of this bill, for the whole site."""
    today, ceiling = plan.day.demand_kw * share, plan.ceiling_kw * share
    highest = demand.get("kw")
    billed_anyway = home.limit_kw * home.min_billed * share
    if highest is not None and today <= highest + .05:
        text = (f"Today adds no new peak. The plan stays at or under {highest:.1f} kW, and going up to a level you "
                "already reached costs nothing extra.")
    elif plan.over_ceiling:
        text = (f"Today raises it to {today:.1f} kW. Staying ready for an outage comes first. "
                "This is the smallest increase the plan could find.")
    elif limit_w and home.min_billed and today <= billed_anyway + .05:
        text = (f"Today reaches {today:.1f} kW, at no extra cost. Your provider bills at least {billed_anyway:.1f} kW "
                f"anyway, {home.min_billed:.0%} of the sanctioned load.")
    elif today > ceiling + .05:
        text = (f"Today can reach {today:.1f} kW, which would raise it. Charging is already as slow as staying ready for "
                "an outage allows, or its times were set by a person and stay as they are.")
    else:
        text = (f"Today can reach {today:.1f} kW. Charging the battery is kept under {ceiling:.1f} kW, "
                "which the home’s own use reaches anyway.")
    fast = None
    if plan.windows:
        fast = with_fast_charging(home, plan).demand_kw * share
    return {**demand, "today_kw": round(today, 1), "ceiling_kw": round(ceiling, 1), "text": text,
            "full_speed_kw": round(fast, 1) if fast and fast > today + .05 else None,
            "limit_kw": round(limit_w * share / 1000, 1) if limit_w else None}


@dataclass
class Inverter:
    """One inverter, and what is known about it now."""
    device: Any
    values: Dict[str, Any]                          # its settings
    stored: Any                                     # InverterGoalModel, or None
    last_writes: Dict[str, Dict[str, Any]]
    telemetry: Optional[Dict[str, Any]]


def name_of(device) -> str:
    return getattr(device, "name", None) or device.serial_number


def _battery_now(telemetry: Optional[Dict[str, Any]], now: datetime, who: str) -> Tuple[float, float]:
    """Level in % and voltage."""
    battery, raw = (telemetry or {}).get("battery") or {}, (telemetry or {}).get("raw") or {}
    try:
        age = (now - datetime.fromisoformat(telemetry["timestamp"])).total_seconds()
    except (TypeError, KeyError, ValueError):
        age = None
    if age is None or age > STALE_AFTER:
        raise GoalError(f"{who} has not reported for more than 10 minutes. A plan needs its battery level.")
    soc = float(battery.get("soc_pct") or raw.get("battery_capacity_pct") or 0)
    if soc <= 0:
        raise GoalError(f"{who} does not report a battery level, so no plan can be made.")
    volts = float(battery.get("voltage_v") or 0)
    return soc, volts if volts >= 10 else 51.2


async def preview(
    *, device, site, site_inverters: int, family: str, goal: str, save_for_peak: bool,
    values: Dict[str, Any], stored, last_writes: Dict[str, Dict[str, Any]],
    telemetry: Optional[Dict[str, Any]], prediction, system_b: SystemBClient,
    demand: Optional[Dict[str, Any]] = None, peak: Optional[Tuple[int, int]] = PEAK,
    today: Optional[str] = None, now: Optional[datetime] = None,
    others: Sequence[Inverter] = (), several_batteries: bool = False,
) -> Dict[str, Any]:
    """
    The plan for the rest of today, in words and as settings.  Sends nothing.
    ``today`` is what a person asked for just for today.  "expected" is for the
    daily results, not for the page.

    ``others`` share the battery of this inverter: they get one plan, and each
    its part of it.  ``several_batteries``: the site has more than one battery,
    so its stored size says nothing about a single one.
    """
    now = now or datetime.now(ZoneInfo(site.timezone or "Asia/Karachi"))
    inverters = [Inverter(device, values, stored, last_writes, telemetry), *others]
    n = len(inverters)
    # Parts of the site: this plan gets one of ``share``
    config, share = site.configuration, max(1, site_inverters) / n if n > 1 else max(1, site_inverters)

    batteries = [_battery_now(x.telemetry, now, name_of(x.device) if n > 1 else "The inverter") for x in inverters]
    soc = min(level for level, _ in batteries)

    def power(x: Inverter) -> float:
        config_kw = float(config.inverter_capacity_kw) if config else 0
        rated = float(((x.telemetry or {}).get("raw") or {}).get("rated_power_w") or 0) / 1000
        return (rated or config_kw / max(1, site_inverters) if n > 1 else config_kw or rated) or 5.0

    each = [gs.Current(family, x.values, volts, int(power(x) * 1000), dict(x.stored.baseline) if x.stored else {})
            for x, (_, volts) in zip(inverters, batteries)]
    inverter_kw = sum(c.inverter_w for c in each) / 1000
    amp_hours = each[0].number({gs.SENERGY: "battery_ah_ah_", gs.POWDRIVE: "battery_capacity_ah"}.get(family, ""), 0)
    of_site = float(config.battery_capacity_kwh) / share if config and config.battery_capacity_kwh else 0
    from_setting = amp_hours * each[0].volts / 1000
    if n > 1:
        battery_kwh = float(stored.battery_kwh or 0)
    else:
        battery_kwh = from_setting or of_site if several_batteries else of_site or from_setting
    if battery_kwh < .5:
        raise GoalError("The battery size is not known. Add it to the site, then look at the plan again.")

    # What a person set on one of them stays, and that part is left alone on all
    fixed: Dict[str, List[Dict[str, Any]]] = {}
    for x in inverters:
        for group, items in gs.fixed_groups(
                family, x.values, x.last_writes, dict(x.stored.released) if x.stored else {}).items():
            known = fixed.setdefault(group, [])
            known += [i for i in items if i["key"] not in [k["key"] for k in known]]
    for c in each:
        c.fixed = set(fixed)
    sells_now, export_now = any(c.sells_now for c in each), sum(c.export_w for c in each) / 1000
    limit_w = (int(float(config.sanctioned_load_kw) * 1000 / share) if config and config.sanctioned_load_kw else None)
    limit_kw = limit_w / 1000 if limit_w else inverter_kw
    net_metering = bool(config and config.net_metering_enabled)
    if family == gs.VOLTRONIC:
        export_kw = 0.0
    elif "export" in fixed or not (goal == "sell" or sells_now):
        export_kw = min(export_now, limit_kw) if sells_now else 0.0
    elif goal == "sell" or net_metering:
        export_kw = min(limit_kw, inverter_kw)
    else:
        export_kw = min(export_now, limit_kw)

    ids = [x.device.id for x in inverters]
    profile = await read_profile(
        system_b, ids, now, float(config.system_capacity_kw) / share if config else inverter_kw,
        TYPICAL_KWH / share, family)

    sunny = await sun_so_far(system_b, ids, now, profile.pv)

    start = now.hour + now.minute // 15 * .25
    if start < DAY_START:
        start += 24
    hours = [hour_of(i) for i in range(SLOTS)]
    use = AWAY_USE if today == "away" else 1
    home = Home(
        soc=soc, battery_kwh=battery_kwh, start=start,
        load=[use * max(.05, profile.load[(now.weekday() + int(t) // 24 - int(start) // 24) % 7][int(t) % 24]) for t in hours],
        pv=[(profile.pv if t < 30 else profile.pv_low)[int(t) % 24] * (sunny if t < 24 else 1) for t in hours],
        pv_low=[profile.pv_low[int(t) % 24] * (min(1, sunny) if t < 24 else 1) for t in hours],
        outages=expected_outages(prediction, start),
        limit_kw=limit_kw, export_kw=export_kw, battery_kw=inverter_kw,
        demand_kw=((demand or {}).get("kw") or 0) / share,
        min_billed=MIN_BILLED if config is None or config.minimum_demand_pct is None
        else float(config.minimum_demand_pct) / 100,
        peak=peak, spare=profile.spare,
    )
    plan = await asyncio.to_thread(make_plan, home, goal, save_for_peak, gs.together(each, start), today)

    # What has to change on each inverter.
    may_raise = net_metering or goal == "sell"
    limits = [limit_w] if n == 1 or limit_w is None else gs.split(limit_w, [c.inverter_w for c in each])
    limits += [None] * (n - len(limits))
    wanted = [gs.wanted(part, c, limit, may_raise) for part, c, limit in zip(gs.parts_of(plan, each), each, limits)]
    changes, unread = [], []
    for group in dict.fromkeys(item["group"] for items in wanted for item in items):
        todo, text, by, known = {}, None, None, True
        for x, items in zip(inverters, wanted):
            item = next((i for i in items if i["group"] == group), None)
            if item is None:
                continue
            text, by = text or item["text"], item["by"]
            if any(k not in x.values for k in item["settings"]):
                known = False                # settings of a group belong together: all or none
                continue
            settings = {k: v for k, v in item["settings"].items() if not gs.same(x.values[k], v)}
            mine = all(((x.last_writes.get(k) or {}).get("params") or {}).get("goal") == GOALS[goal] for k in settings)
            if settings and not (mine and all(gs.close(k, x.values[k], v) for k, v in settings.items())):
                todo[x.device.id] = settings
        if n > 1:
            text = gs.text_for_all(group, plan, each, limit_w) or text
        if not known:
            unread.append(text)
        elif todo:
            changes.append({"group": group, "text": text, "by": by, "settings": todo.get(device.id, {}), **({
                "inverters": [{"device_id": str(x.device.id), "name": name_of(x.device), "settings": todo[x.device.id]}
                              for x in inverters if x.device.id in todo]} if n > 1 else {})})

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
    if abs(sunny - 1) > .1:
        notes.append(f"The panels made {'more' if sunny > 1 else 'less'} than expected so far, so the rest of today "
                     f"is expected {abs(sunny - 1):.0%} {'higher' if sunny > 1 else 'lower'}.")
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
    elif not all(c.can_schedule for c in each):
        notes.append("The battery is controlled by voltage, not by percentage. The plan cannot set a level to keep "
                     "until “Battery is controlled by” is set to Capacity.")
    if unread:
        notes.append("Not all settings could be read, so these parts are left out: " + " ".join(unread))
    if n > 1:
        notes.append(f"{n} inverters share this battery, so they get one plan. " + (
            f"It uses {n} of {site_inverters} equal parts of the sanctioned load." if share > 1 else
            "Each does a part of it."))
    elif share > 1:
        notes.append(f"This site has {share} inverters. Each plan uses an equal share of the sanctioned load.")

    battery_now = f"Battery {soc:.0f}%"
    outage = (f"outage expected {clock(home.outages[0][0])} to {clock(home.outages[0][1])}" if home.outages
              else "no outage expected")
    sun_kwh = sum(home.pv[i] for i in range(plan.day.begin, min(SLOTS, 96))) * .25
    return {
        "goal": goal, "goal_name": GOALS[goal], "save_for_peak": save_for_peak, "today": today,
        "expected": {**_expected(plan, home, share), "models": profile.models, "spare": profile.spare,
                     "inverters": [str(i) for i in ids], "battery_set": stored.battery_kwh if n > 1 else None},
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
        "demand": _demand(plan, demand or {}, home, share, limit_w),
        "usual": {"weekday": now.strftime("%A"), "by_weekday": profile.days >= HISTORY_DAYS,
                  "load_kw": [round(x, 2) for x in profile.load[now.weekday()]]},
        "why": plan.why, "notes": notes, "changes": changes,
        "fixed": [{"group": g, "keys": [x["key"] for x in items],
                   "by": "device" if any(x["by"] == "device" for x in items) else "user"}
                  for g, items in fixed.items()],
        "reason": f"{battery_now}, about {sun_kwh:.0f} kWh of sun still expected, {outage}",
    }
