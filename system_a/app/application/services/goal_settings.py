"""
Turns a plan into the settings of each inverter family, and back.

The setting ids are those of register_maps/*.json and the Voltronic commands.
A setting that is read-only there is still planned and shown; it is not sent.
"""
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from .goal_planner import HORIZON, SLOTS, STEP, Fixed, Plan, Window, clock, hour_of, slot_of

SENERGY = "senergy"
POWDRIVE = "powdrive"
VOLTRONIC = "voltronic"
_N = (1, 2, 3)
_PROGRAMS = (1, 2, 3, 4, 5, 6)

# Which settings a goal may change, by what they do.  What a person set in a
# group stays as it is, and the plan works around it.
GROUPS: Dict[str, Dict[str, List[str]]] = {
    SENERGY: {
        "strategy": ["hybrid_work_mode"],
        "charge_power": ["max_charge_power"],
        "charge_stop": ["capacity_of_charger_end_soc_"],
        "export": ["maximum_feed_in_grid_power"],
        "reserve": ["grid_tied_stop_discharge_soc"],
        "windows": [
            "grid_charge", "maximum_grid_charge_power", "capacity_of_grid_charger_end", "time_based_control_enable",
            *(f"{k}_{n}" for n in _N for k in (
                "charge_frequency", "charge_start_time", "charge_end_time", "charge_power", "charger_end_soc",
                "discharge_start_time", "discharge_end_time")),
        ],
    },
    POWDRIVE: {
        "strategy": ["limit_control_function", "solar_sell"],
        "charge_power": ["battery_max_charge_current_a"],
        "export": ["max_export_power_w"],
        "schedule": [
            "tou_selling", "tou_weekdays", "grid_charge_battery_current_a",
            *(f"prog{n}_{k}" for k in ("time", "power_w", "capacity_pct", "charge_mode") for n in _PROGRAMS),
        ],
    },
    VOLTRONIC: {
        "strategy": ["set_output_priority"],
        "charge_power": ["set_max_charging_current"],
    },
}
# Read for the plan, never changed by it.
_ALSO_READ = {
    SENERGY: ["capacity_of_discharger_end_eod_", "battery_ah_ah_"],
    POWDRIVE: ["battery_shutdown_capacity_pct", "battery_capacity_ah", "battery_mode_source"],
    VOLTRONIC: [],
}


def family_of(manufacturer: Optional[str]) -> Optional[str]:
    """The stored protocol only says "modbus_tcp"; the maker tells the family."""
    name = (manufacturer or "").lower()
    for word, family in (("voltronic", VOLTRONIC), ("senergy", SENERGY), ("powdrive", POWDRIVE), ("deye", POWDRIVE)):
        if word in name:
            return family
    return None


def goals_of(family: str) -> List[str]:
    """Voltronic has no export limit that can be set."""
    return ["self", "care"] if family == VOLTRONIC else ["self", "sell", "care"]


def goal_keys(family: str) -> Set[str]:
    return {key for keys in GROUPS[family].values() for key in keys}


def keys_to_read(family: str) -> List[str]:
    return [k for keys in GROUPS[family].values() for k in keys] + _ALSO_READ[family]


def _hours(hhmm: Any) -> float:
    return int(hhmm) // 100 + int(hhmm) % 100 / 60


def _hhmm(hour: float) -> int:
    return int(clock(hour).replace(":", ""))


def _in_day(hour: float, start: float) -> float:
    """A time of day as an hour of the planning day that starts at ``start``."""
    return hour if hour >= start - 1e-9 else hour + 24


@dataclass
class Current:
    """The settings the inverter has now."""
    family: str
    values: Dict[str, Any]
    volts: float                    # of the battery, to turn watts into amps
    inverter_w: int
    baseline: Dict[str, Any] = field(default_factory=dict)   # before the first goal
    fixed: Set[str] = field(default_factory=set)             # groups a person set

    def number(self, key: str, default: float) -> float:
        value = self.values.get(key)
        return default if value is None else float(value)

    def original(self, key: str, default: float) -> float:
        value = self.baseline.get(key, self.values.get(key))
        return default if value is None else float(value)

    @property
    def by_percent(self) -> bool:
        """Powdrive ignores the percentages when it goes by voltage."""
        return self.family != POWDRIVE or self.number("battery_mode_source", 1) == 1

    @property
    def can_schedule(self) -> bool:
        return self.family != VOLTRONIC and self.by_percent

    @property
    def charge_w(self) -> int:
        """
        Fastest charging.  A goal may charge slower than the inverter was set
        to before any goal, never faster.
        """
        pick = self.number if "charge_power" in self.fixed else self.original
        if self.family == SENERGY:
            watts = pick("max_charge_power", self.inverter_w)
        else:
            key = "battery_max_charge_current_a" if self.family == POWDRIVE else "set_max_charging_current"
            watts = pick(key, self.inverter_w / self.volts) * self.volts
        return max(200, int(min(watts, self.inverter_w) // 100 * 100))

    @property
    def sells_now(self) -> bool:
        if self.family == SENERGY:
            return self.number("maximum_feed_in_grid_power", 0) > 0
        return self.family == POWDRIVE and bool(self.number("solar_sell", 0))

    @property
    def export_w(self) -> float:
        key = {SENERGY: "maximum_feed_in_grid_power", POWDRIVE: "max_export_power_w"}.get(self.family)
        return self.number(key, 0) if key else 0

    def limits(self, start: float) -> Fixed:
        """What a plan that starts at ``start`` has to accept."""
        floor_key = {SENERGY: "capacity_of_discharger_end_eod_", POWDRIVE: "battery_shutdown_capacity_pct"}
        keep = windows = None
        if self.family == SENERGY:
            if "reserve" in self.fixed:
                keep = [self.number("grid_tied_stop_discharge_soc", 20)] * SLOTS
            if "windows" in self.fixed:
                windows = self._senergy_windows(start)
        elif self.family == POWDRIVE and "schedule" in self.fixed and self.by_percent:
            keep, windows = self._powdrive_schedule(start)
        first = None
        if "strategy" in self.fixed:
            first = (self.number("hybrid_work_mode", 0) == 1 if self.family == SENERGY else
                     self.family == POWDRIVE and self.number("limit_control_function", 1) == 0)
        stop = "charge_stop" in self.fixed
        return Fixed(
            floor=self.number(floor_key.get(self.family, ""), 20 if self.family == VOLTRONIC else 10),
            charge_w=self.charge_w,
            charge_stop=(self.number if stop else self.original)("capacity_of_charger_end_soc_", 100)
            if self.family == SENERGY else 100,
            can_stop_charge=self.family == SENERGY,
            can_schedule=self.can_schedule,
            charge_w_pinned="charge_power" in self.fixed,
            charge_stop_pinned=stop,
            first=first, keep=keep, windows=windows,
        )

    def _cut(self, begin: float, end: float, soc: float, watts: float, start: float) -> List[Window]:
        """A daily window as parts of the planning day, on quarter hours."""
        begin, end = round(begin / STEP) * STEP, round(end / STEP) * STEP
        if end <= begin:
            end += 24
        parts = []
        for day in (-24, 0, 24):
            a, b = max(begin + day, start), min(end + day, HORIZON)
            if b > a:
                parts.append(Window(a, b, soc, int(watts)))
        return parts

    def _senergy_windows(self, start: float) -> List[Window]:
        if not self.number("grid_charge", 0) or not self.number("time_based_control_enable", 0):
            return []
        windows = []
        for n in _N:
            a, b = (self.number(f"charge_{k}_time_{n}", 0) for k in ("start", "end"))
            if a != b:
                windows += self._cut(_hours(a), _hours(b), self.number(f"charger_end_soc_{n}", 100),
                                     min(self.number(f"charge_power_{n}", self.inverter_w),
                                         self.number("maximum_grid_charge_power", self.inverter_w)), start)
        return sorted(windows, key=lambda w: w.start)

    def _powdrive_schedule(self, start: float) -> Tuple[List[float], List[Window]]:
        floor = self.number("battery_shutdown_capacity_pct", 10)
        if not self.number("tou_selling", 0):
            return [floor] * SLOTS, []
        times = [_hours(self.number(f"prog{n}_time", 0)) for n in _PROGRAMS]
        keep, windows = [], []
        for i in range(SLOTS):
            hour = hour_of(i) % 24
            passed = [n for n, t in enumerate(times) if t <= hour + 1e-9]
            program = (max(passed, key=lambda n: (times[n], n)) if passed else
                       max(range(6), key=lambda n: (times[n], n))) + 1
            keep.append(self.number(f"prog{program}_capacity_pct", floor))
        for n in _PROGRAMS:
            end = times[n % 6]
            if int(self.number(f"prog{n}_charge_mode", 0)) & 1 and end != times[n - 1]:
                watts = min(self.number(f"prog{n}_power_w", self.inverter_w),
                            self.number("grid_charge_battery_current_a", 0) * self.volts)
                windows += self._cut(times[n - 1], end, self.number(f"prog{n}_capacity_pct", floor), watts, start)
        return keep, sorted(windows, key=lambda w: w.start)


# ---- several inverters on one battery ------------------------------------------------

def split(total: float, weights: List[float]) -> List[int]:
    """A power in parts of 100 W that add up to it, by weight."""
    steps, whole = int(total // 100), sum(weights) or 1
    exact = [steps * w / whole for w in weights]
    parts = [int(x + 1e-9) for x in exact]
    for i in sorted(range(len(parts)), key=lambda i: parts[i] - exact[i])[:steps - sum(parts)]:
        parts[i] += 1
    return [100 * p for p in parts]


def together(inverters: List[Current], start: float) -> Fixed:
    """What one plan for all of them has to accept."""
    each = [c.limits(start) for c in inverters]
    if len(each) == 1:
        return each[0]
    windows = None
    if each[0].windows is not None:
        # Charging at the same time adds up
        all_windows = [w for f in each for w in f.windows]
        edges = sorted({t for w in all_windows for t in (w.start, w.end)})
        windows = []
        for a, b in zip(edges, edges[1:]):
            now = [w for w in all_windows if w.start <= a and b <= w.end]
            if now:
                windows.append(Window(a, b, max(w.soc for w in now), sum(w.watts for w in now)))
    return replace(
        each[0],
        floor=max(f.floor for f in each), charge_w=sum(f.charge_w for f in each),
        charge_stop=min(f.charge_stop for f in each),
        can_schedule=all(f.can_schedule for f in each),
        first=None if each[0].first is None else any(f.first for f in each),
        keep=None if each[0].keep is None else [max(level) for level in zip(*(f.keep for f in each))],
        windows=windows)


def parts_of(plan: Plan, inverters: List[Current]) -> List[Plan]:
    """The part of each inverter: the same levels and times, and a share of the power."""
    if len(inverters) == 1:
        return [plan]
    weights = [c.charge_w for c in inverters]
    charge = split(plan.setup.charge_w, weights)
    watts = [split(w.watts, weights) for w in plan.windows]
    return [
        replace(plan, setup=replace(
            plan.setup, charge_w=max(200, charge[i]),
            windows=tuple(replace(w, watts=part[i]) for w, part in zip(plan.windows, watts) if part[i])))
        for i in range(len(inverters))]


def _power(watts: float) -> str:
    return f"{watts / 1000:.1f}".rstrip("0").rstrip(".") + " kW"


def wanted(plan: Plan, now: Current, limit_w: Optional[int], may_raise_export: bool) -> List[Dict[str, Any]]:
    """
    What the inverter has to hold for this plan: a list of
    {group, text, by, settings}, also for what it holds already.
    ``limit_w`` is the sanctioned load, None when it is not known.
    """
    out: List[Dict[str, Any]] = []

    def add(group: str, text: str, settings: Dict[str, Any], by: str = "goal") -> None:
        if group not in now.fixed:
            out.append({"group": group, "text": text, "by": by, "settings": settings})

    first, windows = plan.setup.first, list(plan.windows)
    selling = "Sell solar first, once the battery holds enough for an outage."
    home_first = "Use solar in the home first."
    if now.family == SENERGY:
        add("strategy", selling if first else home_first, {"hybrid_work_mode": 1 if first else 0})
    elif now.family == POWDRIVE:
        if first:
            add("strategy", selling, {"limit_control_function": 0, "solar_sell": 1})
        elif now.number("limit_control_function", 1) == 0:
            # 1 or 2 depends on where the CT clamp is: only "sell first" is undone.
            add("strategy", home_first, {
                "limit_control_function": int(now.baseline.get("limit_control_function") or 2)})
    else:
        add("strategy", "Run the home on solar, then battery, and the grid last.", {"set_output_priority": "sbu"})

    if plan.steps and now.can_schedule:
        if now.family == SENERGY:
            add("reserve", f"Keep {plan.reserve}% of the battery for an outage.",
                {"grid_tied_stop_discharge_soc": plan.reserve})
            add("windows", _windows_text(windows), _senergy_windows(windows, now))
        else:
            add("schedule", _windows_text(windows) + f" Keep {plan.reserve}% of the battery for an outage, "
                "and less as the night passes.", _powdrive_programs(plan, now))

    watts = int(plan.setup.charge_w)
    text = f"Charge the battery with at most {_power(watts)}."
    if now.family == SENERGY:
        add("charge_power", text, {"max_charge_power": watts})
        add("charge_stop", f"Stop charging the battery at {plan.setup.charge_stop:g}%.",
            {"capacity_of_charger_end_soc_": int(plan.setup.charge_stop)})
    else:
        key = "battery_max_charge_current_a" if now.family == POWDRIVE else "set_max_charging_current"
        amps = math.floor(watts / now.volts)
        if watts >= now.charge_w and now.original(key, amps) - amps < 100 / now.volts + 1:
            amps = int(now.original(key, amps))            # only rounding: leave it as it was
        if now.family == VOLTRONIC:
            amps = max(10, amps // 10 * 10)                # it accepts steps of 10 A
        add("charge_power", text, {key: amps})

    if limit_w is not None and now.family != VOLTRONIC:
        limit = min(limit_w, now.inverter_w)
        if now.export_w > limit or (may_raise_export and now.export_w < limit):
            key = "maximum_feed_in_grid_power" if now.family == SENERGY else "max_export_power_w"
            add("export", f"Never send more than {_power(limit)} to the grid. That is your sanctioned load.",
                {key: limit}, by="site")
    return out


def text_for_all(group: str, plan: Plan, inverters: List[Current], limit_w: Optional[int]) -> Optional[str]:
    """The words for a change that several inverters do together, with the power of all of them."""
    if group in ("windows", "schedule"):
        keep = (f" Keep {plan.reserve}% of the battery for an outage, and less as the night passes."
                if group == "schedule" else "")
        return _windows_text(list(plan.windows)) + keep
    if group == "charge_power":
        return f"Charge the battery with at most {_power(plan.setup.charge_w)}, all inverters together."
    if group == "export" and limit_w:
        limit = min(limit_w, sum(c.inverter_w for c in inverters))
        return f"Never send more than {_power(limit)} to the grid, all inverters together. That is your sanctioned load."
    return None


def _windows_text(windows: List[Window]) -> str:
    if not windows:
        return "No grid charging. Solar is enough."
    return "Charge from the grid " + ", and again ".join(
        f"{clock(w.start)} to {clock(w.end)}, at most {_power(w.watts)}, up to {w.soc:g}%" for w in windows) + "."


def _senergy_windows(windows: List[Window], now: Current) -> Dict[str, Any]:
    if not windows:
        return {"grid_charge": 0}
    parts: List[Tuple[int, int, Window]] = []
    for w in windows:                      # a window may not pass midnight
        if w.start < 24 < w.end:
            parts += [(_hhmm(w.start), 2359, w), (0, _hhmm(w.end), w)]
        else:
            parts.append((_hhmm(w.start), 2359 if w.end % 24 == 0 else _hhmm(w.end), w))
    settings: Dict[str, Any] = {
        "grid_charge": 1,
        "time_based_control_enable": 1,
        "maximum_grid_charge_power": max(w.watts for w in windows),
        "capacity_of_grid_charger_end": int(max(w.soc for w in windows)),
    }
    for n in _N:
        if n <= len(parts):
            begin, end, w = parts[n - 1]
            settings.update({
                f"charge_frequency_{n}": 1, f"charge_start_time_{n}": begin, f"charge_end_time_{n}": end,
                f"charge_power_{n}": w.watts, f"charger_end_soc_{n}": int(w.soc)})
        else:
            settings.update({f"charge_start_time_{n}": 0, f"charge_end_time_{n}": 0})
        # Old discharge windows would run too, once the schedule is followed.
        settings.update({f"discharge_start_time_{n}": 0, f"discharge_end_time_{n}": 0})
    return settings


def _powdrive_programs(plan: Plan, now: Current) -> Dict[str, Any]:
    """The reserve curve and the charging windows as six programs of one day."""
    begin = plan.day.begin
    day: List[Tuple[int, bool, int]] = []            # level, grid, watts per quarter hour
    for q in range(int(24 / STEP)):
        hour = _in_day(q * STEP, hour_of(begin))
        i = slot_of(hour)
        if i >= SLOTS:                               # after 10:00 tomorrow: as today
            i -= int(24 / STEP)
        t = hour_of(i)
        window = next((w for w in plan.windows if w.start <= t + 1e-9 < w.end), None)
        if window:
            day.append((int(window.soc), True, window.watts))
        else:
            day.append((math.ceil(min(100, plan.setup.keep[i]) - 1e-9), False, now.inverter_w))
    runs: List[List[Any]] = []                       # [first quarter, level, grid, watts]
    for q, slot in enumerate(day):
        if not runs or runs[-1][1:] != list(slot):
            runs.append([q, *slot])
    total = len(day)

    def length(j: int) -> int:
        return (runs[j + 1][0] if j + 1 < len(runs) else total) - runs[j][0]

    while len(runs) > 6:
        # Join the two neighbours without grid charging that add the least reserve.
        pairs = [j for j in range(len(runs) - 1) if not runs[j][2] and not runs[j + 1][2]]
        if pairs:
            j = min(pairs, key=lambda j: abs(runs[j][1] - runs[j + 1][1])
                    * length(j if runs[j][1] < runs[j + 1][1] else j + 1))
            runs[j][1] = max(runs[j][1], runs[j + 1][1])
        else:
            # Only a gap between two charging windows is left: hold the level in it.
            j = min(range(len(runs) - 1), key=lambda j: length(j) if not runs[j][2] else length(j + 1))
            runs[j][1:] = [max(runs[j][1], runs[j + 1][1]), True, min(runs[j][3], runs[j + 1][3])]
        runs.pop(j + 1)
    while len(runs) < 6:                             # the inverter wants six rising times
        j = max(range(len(runs)), key=length)
        runs.insert(j + 1, [runs[j][0] + length(j) // 2, *runs[j][1:]])

    settings: Dict[str, Any] = {"tou_selling": 1, "tou_weekdays": 127}
    if plan.windows:
        settings["grid_charge_battery_current_a"] = max(1, math.floor(max(w.watts for w in plan.windows) / now.volts))
    for n, (q, level, grid, watts) in zip(_PROGRAMS, runs):
        generator = int(now.number(f"prog{n}_charge_mode", 0)) & 2
        settings.update({
            f"prog{n}_time": _hhmm(q * STEP), f"prog{n}_power_w": int(watts),
            f"prog{n}_capacity_pct": int(level), f"prog{n}_charge_mode": generator | int(grid)})
    return settings


def same(a: Any, b: Any) -> bool:
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return a == b


def close(key: str, a: Any, b: Any) -> bool:
    """A difference too small to write again for."""
    if same(a, b):
        return True
    try:
        x, y = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if key.endswith("_time") or "_time_" in key:
        return abs(_hours(x) - _hours(y)) <= .5
    if "soc" in key or "capacity" in key:
        return abs(x - y) < 5
    if "power" in key or "current" in key:
        return abs(x - y) <= .1 * max(abs(x), abs(y))
    return False


def _time(value: Optional[str]) -> datetime:
    return datetime.fromisoformat(value) if value else datetime.min.replace(tzinfo=timezone.utc)


def fixed_groups(family: str, values: Dict[str, Any], last_writes: Dict[str, Dict[str, Any]],
                 released: Dict[str, str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    The groups a goal must leave alone: {group: [{key, by}]}, by "user" for a
    value a person set here, "device" for one changed on the inverter itself.
    ``released`` holds when a group was returned to automatic.
    """
    out: Dict[str, List[Dict[str, Any]]] = {}
    for group, keys in GROUPS[family].items():
        for key in keys:
            write = last_writes.get(key)
            if not write or key not in values or _time(write["at"]) <= _time(released.get(group)):
                continue
            changed = not same(values[key], write["value"])
            if changed and not write["confirmed"]:
                continue
            by_goal = (write.get("params") or {}).get("source") == "goal"
            if changed or not by_goal:
                out.setdefault(group, []).append({"key": key, "by": "device" if changed else "user"})
    return out
