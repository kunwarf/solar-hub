"""
Plans one day for one inverter: how much battery to keep for an outage, when
the grid has to help, and what that means for each goal.

Pure calculation: no database, no inverter.  Hours count from the start of the
planning day, which runs from 06:00 today to 10:00 tomorrow (34).

Order of the rules: import and export limits, then outage protection, then the
highest 30-minute demand, then the goal.  The grid charges the battery only
when it would otherwise not last through an outage, never to save money.
"""
import math
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

from .forecast import SPARE

STEP = 0.25                 # hours
DAY_START, HORIZON = 6, 34
SLOTS = int((HORIZON - DAY_START) / STEP)
EFFICIENCY = 0.95           # one way
MIN_BILLED = .25            # share of the sanctioned load that is billed as demand anyway, unless the site says
PEAK = (18, 22)             # hours when power costs most, unless the tariff of the site says
EVENING = (18, 22)          # the heavy hours of a home: charge before or after them
FOREVER = 99.0              # "until the sun returns"
AWAY_USE = .35              # of the usual home use, while nobody is there
_EPS = 1e-9

# "Just for today": what a person asked for until 06:00
TODAY = {
    "full": "Charge to 100% now",
    "nogrid": "No grid charging today",
    "away": "We are away",
    "pause": "Pause automation",
    "safe": "Not today",
}

GOALS = {
    "self": "Maximise self-sufficiency",
    "sell": "Sell as much as allowed",
    "care": "Make the battery last",
}


def hour_of(slot: int) -> float:
    return DAY_START + slot * STEP


def slot_of(hour: float) -> int:
    return round((hour - DAY_START) / STEP)


def clock(hour: float) -> str:
    minutes = round(hour * 60) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True)
class Window:
    """Grid charging from start to end, up to a battery level."""
    start: float
    end: float
    soc: float
    watts: int


@dataclass(frozen=True)
class Home:
    """What is known about the home.  The lists hold one kW value per slot."""
    soc: float
    battery_kwh: float
    load: List[float]
    pv: List[float]                       # the solar expected
    pv_low: List[float]                   # the solar of a poor day
    outages: List[Tuple[float, float]] = field(default_factory=list)
    start: float = DAY_START
    limit_kw: float = 5.0                 # sanctioned load: import and export
    export_kw: float = 5.0                # what the inverter may export
    battery_kw: float = 5.0               # what the battery may deliver
    demand_kw: float = 0.0                # highest demand on this bill so far
    min_billed: float = MIN_BILLED
    peak: Optional[Tuple[int, int]] = PEAK      # None: power costs the same all evening
    spare: float = SPARE                  # how much more than the predicted use is kept


@dataclass(frozen=True)
class Fixed:
    """What the plan has to accept: the hardware, and what a person set."""
    floor: float = 10
    charge_w: int = 5000                  # never charged faster than this
    charge_stop: float = 100
    can_stop_charge: bool = True
    can_schedule: bool = True             # grid charging and reserve can be set
    charge_w_pinned: bool = False
    charge_stop_pinned: bool = False
    first: Optional[bool] = None          # sell first, set by a person
    keep: Optional[List[float]] = None    # reserve per slot, set by a person
    windows: Optional[List[Window]] = None


@dataclass(frozen=True)
class _Setup:
    floor: float
    charge_w: float
    charge_stop: float
    first: bool
    keep: List[float]
    windows: Tuple[Window, ...] = ()
    sell_at: float = 100


@dataclass
class Day:
    """A simulated day; one entry per slot from ``begin`` on."""
    begin: int
    soc0: float
    soc: List[float]
    grid_in: List[float]
    grid_out: List[float]
    bought: float
    unused: float
    missing: float                        # kWh short in the known outages
    demand_kw: float                      # highest 30-minute average
    self_sufficiency: float

    def soc_at(self, hour: float) -> float:
        i = slot_of(hour) - 1 - self.begin
        return self.soc0 if i < 0 else self.soc[min(i, len(self.soc) - 1)]


@dataclass
class Plan:
    goal: str
    setup: _Setup
    day: Day
    without: Day                          # the same day without a plan
    reserve: int                          # % kept at dusk
    steps: List[Tuple[float, int]]        # reserve through the night
    why: List[str]
    sun: Tuple[Optional[float], Optional[float], float]
    hours_now: float                      # how long the home runs if the grid fails now
    weakest: Tuple[float, float]          # hours covered at the worst moment, and when
    ceiling_kw: float
    too_low: bool                         # the grid is needed for protection
    over_ceiling: bool

    @property
    def windows(self) -> Tuple[Window, ...]:
        return self.setup.windows


def _simulate(home: Home, setup: _Setup, pv: List[float]) -> Day:
    cap, begin = home.battery_kwh, slot_of(home.start)
    energy = start = cap * home.soc / 100
    top, max_charge = cap * setup.charge_stop / 100, setup.charge_w / 1000
    sell_from = cap * setup.sell_at / 100 - 1e-6
    windows = [(slot_of(w.start), slot_of(w.end), cap * w.soc / 100, w.watts / 1000) for w in setup.windows]
    outages = [(slot_of(a), slot_of(b)) for a, b in home.outages]
    socs, grid_in, grid_out = [], [], []
    bought = unused = missing = wanted = demand = previous = 0.0
    for i in range(begin, SLOTS):
        out = any(a <= i < b for a, b in outages)
        net = pv[i] - home.load[i]
        gin = gout = charge = 0.0
        if net > 0:
            limit = 0.0 if out else home.export_kw
            room = max(0.0, (top - energy) / EFFICIENCY / STEP)
            if setup.first and energy >= sell_from:
                gout = min(net, limit)
                charge = min(net - gout, max_charge, room)
            else:
                charge = min(net, max_charge, room)
                gout = min(net - charge, limit)
            energy += charge * EFFICIENCY * STEP
            unused += (net - charge - gout) * STEP
        else:
            low = cap * (setup.floor if out else max(setup.floor, setup.keep[i])) / 100
            used = min(-net, home.battery_kw, max(0.0, (energy - low) * EFFICIENCY / STEP))
            energy -= used / EFFICIENCY * STEP
            if out:
                missing += (-net - used) * STEP
            else:
                gin = -net - used
        if not out:
            for a, b, target, kw in windows:
                if a <= i < b:
                    if energy < target:
                        extra = max(0.0, min(
                            kw, max_charge - charge, home.limit_kw - gin,
                            (target - energy) / EFFICIENCY / STEP,
                            max(0.0, (top - energy) / EFFICIENCY / STEP),
                        ))
                        energy += extra * EFFICIENCY * STEP
                        gin += extra
                    break
        bought += gin * STEP
        wanted += home.load[i] * STEP
        demand = max(demand, (gin + previous) / 2)
        previous = gin
        socs.append(energy / cap * 100)
        grid_in.append(gin)
        grid_out.append(gout)
    stored = (energy - start) * EFFICIENCY
    share = (wanted - missing - bought + stored) / wanted * 100 if wanted else 100.0
    return Day(begin, home.soc, socs, grid_in, grid_out, bought, unused, missing, demand,
               min(100.0, max(0.0, share)))


def _runs_for(home: Home, energy: float, slot: int, floor: float) -> float:
    """Hours the home runs without the grid from this slot on."""
    least = home.battery_kwh * floor / 100 - 1e-6
    for i in range(slot, SLOTS):
        net = home.pv[i] - home.load[i]
        if net > 0:
            energy = min(home.battery_kwh, energy + net * EFFICIENCY * STEP)
        else:
            energy += net / EFFICIENCY * STEP
            if energy < least:
                return (i - slot) * STEP
    return FOREVER


def _weakest(home: Home, day: Day, floor: float) -> Tuple[float, float]:
    worst = (FOREVER, home.start)
    for i in range(day.begin, min(SLOTS, slot_of(30))):
        if any(a <= hour_of(i) + _EPS < b for a, b in home.outages):
            continue
        soc = day.soc[i - day.begin - 1] if i > day.begin else home.soc
        hours = _runs_for(home, soc / 100 * home.battery_kwh, i, floor)
        if hours < worst[0]:
            worst = (hours, hour_of(i))
    return worst


def _sun_hours(home: Home) -> Tuple[Optional[float], Optional[float], float]:
    """When solar of a poor day covers the home: from, until, and tomorrow from."""
    enough = [home.pv_low[i] >= home.load[i] for i in range(SLOTS)]
    today = [i for i in range(slot_of(20)) if enough[i]]
    tomorrow = next((hour_of(i) for i in range(slot_of(30), SLOTS) if enough[i]), float(HORIZON))
    if not today:
        return None, None, tomorrow
    return hour_of(today[0]), hour_of(today[-1]) + STEP, tomorrow


def _needed(home: Home, sun, floor: float) -> List[float]:
    """Battery % needed at each slot to last until the sun is enough again."""
    first, last, tomorrow = sun
    needs = []
    for i in range(SLOTS):
        t = hour_of(i)
        until = tomorrow if first is None or t >= last else first if t < first else last
        short = sum(max(0.0, home.load[j] - home.pv_low[j]) for j in range(i, slot_of(until))) * STEP
        needs.append(floor + short / EFFICIENCY * home.spare / home.battery_kwh * 100)
    return needs


def make_plan(home: Home, goal: str, save_for_peak: bool = False, fixed: Fixed = Fixed(),
              today: Optional[str] = None) -> Plan:
    """``today`` is what a person asked for just for today, see TODAY."""
    floor, begin, why = fixed.floor, slot_of(home.start), []
    charge_w, charge_stop = fixed.charge_w, fixed.charge_stop
    full_until = None
    if today == "full" and fixed.can_schedule and fixed.windows is None:
        full_until = EVENING[0] if home.start < EVENING[0] - 1 else min(30, home.start + 6)
        why.append(f"You asked for a full battery. It is charged as fast as the limits allow, and kept until "
                   f"{clock(full_until)}.")
    elif goal == "care":
        gentle = math.floor(home.battery_kwh * 1000 / 6 / 100 + _EPS) * 100
        if not fixed.charge_w_pinned:
            charge_w = min(charge_w, gentle)
        if fixed.can_stop_charge and not fixed.charge_stop_pinned:
            charge_stop = min(charge_stop, 90)
        why.append(f"The battery is charged gently, with at most {charge_w:,} W"
                   + (f", and only up to {charge_stop:g}%." if fixed.can_stop_charge else "."))
    first = goal == "sell" if fixed.first is None else fixed.first

    sun = _sun_hours(home)
    raw = _needed(home, sun, floor)
    least = max(20, floor) if goal == "care" or today == "away" else floor
    need = [min(charge_stop, 100 if full_until and home.start <= hour_of(i) < full_until else max(least, x))
            for i, x in enumerate(raw)]
    dusk = DAY_START if sun[1] is None else sun[1]
    dusk_slot = slot_of(dusk)
    # The inverter holds steps, not a curve: a new one every 4 hours, rounded to the safe side.
    stepped = [need[i] if i < dusk_slot else need[dusk_slot + (i - dusk_slot) // 16 * 16] for i in range(SLOTS)]
    if full_until:
        stepped = [max(x, need[i]) if hour_of(i) < full_until else x for i, x in enumerate(stepped)]
    saves = today != "safe" and goal == "self" and save_for_peak and home.peak and fixed.keep is None and dusk < home.peak[0] and fixed.can_schedule
    if fixed.keep is not None:
        keep = fixed.keep
    elif not fixed.can_schedule:
        keep = [floor] * SLOTS
    elif saves:
        keep = [100 if dusk <= hour_of(i) < home.peak[0] else x for i, x in enumerate(stepped)]
    else:
        keep = stepped
    setup = _Setup(floor, charge_w, charge_stop, first, keep, sell_at=need[dusk_slot])

    if sun[0] is None:
        why.append("On a poor day solar never covers what the home uses, so the battery has to be ready "
                   f"until {clock(sun[2])} tomorrow.")
    else:
        why.append(f"Even on a poor day, solar covers the home from about {clock(sun[0])} to {clock(sun[1])}. "
                   f"After that the battery has to last until {clock(sun[2])} tomorrow.")
    if raw[dusk_slot] > 100:
        why.append("That is more than this battery holds, so the plan aims for the fullest battery it can.")
    else:
        why.append(f"With {home.spare - 1:.0%} to spare that means {math.ceil(raw[dusk_slot])}% at {clock(dusk)}, and less with "
                   "every hour that passes.")

    # Leave room in the battery for midday solar above the export limit.
    if not first and not full_until and not fixed.charge_w_pinned and home.export_kw > 0 and home.start < dusk:
        full = _simulate(home, setup, home.pv)
        level = _simulate(home, setup, home.pv_low).soc_at(18)
        best, best_w = full.unused, charge_w
        if full.unused > .2:
            for watts in range(500, int(charge_w), 100):
                slower = replace(setup, charge_w=watts)
                day = _simulate(home, slower, home.pv)
                if day.unused < best - .05 and _simulate(home, slower, home.pv_low).soc_at(18) >= level - 3:
                    best, best_w = day.unused, watts
        if best_w < charge_w:
            setup = replace(setup, charge_w=best_w)
            why.append(f"Midday solar goes above the {home.export_kw:g} kW export limit. Charging at {best_w:,} W keeps "
                       f"room in the battery, so {full.unused - best:.1f} kWh is stored instead of wasted.")
    if first:
        why.append(f"Solar is sold first, up to {home.export_kw:g} kW, but only once the battery holds enough for "
                   "an outage.")
    if saves:
        why.append(f"From {clock(dusk)} the battery waits. What is not needed for an outage is used from "
                   f"{clock(home.peak[0])}, when power costs most.")

    poor = _simulate(home, setup, home.pv_low)
    ceiling = max(home.demand_kw, home.limit_kw * home.min_billed, poor.demand_kw)
    if today == "nogrid":
        fixed = replace(fixed, windows=[])
    windows, too_low, over = _grid_charging(home, setup, need, sun, poor, ceiling, fixed, full_until)
    setup = replace(setup, windows=windows)
    day = _simulate(home, setup, home.pv)
    if windows and fixed.windows is None:
        times = ", then ".join(f"{clock(w.start)}–{clock(w.end)} at up to {w.watts:,} W, stopping at {w.soc:g}%"
                               for w in windows)
        why.append(f"On a poor day solar alone would leave the battery too low for an outage. So the grid may charge "
                   f"{times}. More sun means less is bought.")
        why.append(f"Reaching that level needs more than {ceiling:.1f} kW from the grid for 30 minutes. Protection "
                   "comes first, and this is the smallest increase found." if over else
                   f"Charging is spread out, so the highest 30-minute demand stays within {ceiling:.1f} kW.")
    elif too_low and not windows:
        why.append("On a poor day the battery would fall below the protected level, but "
                   + ("you asked for no grid charging today." if today == "nogrid" else
                      "grid charging was turned off by hand." if fixed.windows is not None else
                      "the plan cannot set charging times on this inverter."))
    elif not too_low:
        why.append("Even on a poor day solar keeps the battery above the protected level. No grid charging is needed.")

    plain = _Setup(floor, fixed.charge_w, fixed.charge_stop, False, [max(floor, 20)] * SLOTS)
    now = max(begin, dusk_slot)
    plan = Plan(
        goal=goal, setup=setup, day=day, without=_simulate(home, plain, home.pv),
        reserve=math.ceil(min(100, keep[now]) - _EPS),
        steps=[(hour_of(i), math.ceil(min(100, keep[i]) - _EPS)) for i in range(dusk_slot, slot_of(30), 16)],
        why=why, sun=sun,
        hours_now=_runs_for(home, home.soc / 100 * home.battery_kwh, begin, floor),
        weakest=_weakest(home, day, floor), ceiling_kw=ceiling, too_low=too_low, over_ceiling=over,
    )
    return _safe_day(home, plan, fixed) if today == "safe" else plan


def _safe_day(home: Home, plan: Plan, fixed: Fixed) -> Plan:
    """
    "Not today": solar, then battery, and tonight's level for an outage kept all
    day.  The grid charges only when the home would be less protected than with
    the plan: at the times of the plan, as fast as needed, without a new peak.
    """
    keep = fixed.keep if fixed.keep is not None else [plan.reserve] * SLOTS
    if not fixed.can_schedule:
        keep = [fixed.floor] * SLOTS

    def day_with(windows) -> Plan:
        setup = _Setup(fixed.floor, fixed.charge_w, fixed.charge_stop, False, keep, tuple(windows))
        day = _simulate(home, setup, home.pv)
        return replace(plan, setup=setup, day=day, weakest=_weakest(home, day, fixed.floor))

    def weaker(a: Plan) -> bool:
        return a.weakest[0] < plan.weakest[0] - .3 or a.day.missing > plan.day.missing + .05

    best = quiet = day_with(fixed.windows or ())
    if fixed.windows is None and plan.windows and weaker(quiet):
        top = max(plan.ceiling_kw, plan.day.demand_kw, quiet.day.demand_kw) + .01
        for tenth in range(10, 0, -1):       # the fastest that adds no peak, else the slowest that protects
            slower = day_with(replace(w, watts=max(200, round(w.watts * tenth / 1000) * 100)) for w in plan.windows)
            if weaker(slower) and best is not quiet:
                break
            best = slower
            if slower.day.demand_kw <= top:
                break
    best.why = [f"You chose “Not today”. The home runs on solar, then battery, and {plan.reserve}% is kept all day for an "
                "outage.", "The grid charges the battery only to keep the home protected." if best.windows else
                "The grid does not charge the battery."]
    best.steps = plan.steps[:1]
    return best


def replay(home: Home, setup: Dict[str, Any]) -> Day:
    """A stored plan on the day as it really was.  ``setup`` is what ``stored_setup`` made."""
    return _simulate(home, _Setup(
        setup["floor"], setup["charge_w"], setup["charge_stop"], setup["first"],
        setup["keep"], tuple(Window(*w) for w in setup["windows"]),
        setup["sell_at"]), home.pv)


def stored_setup(plan: Plan) -> Dict[str, Any]:
    s = plan.setup
    return {
        "floor": s.floor, "charge_w": s.charge_w, "charge_stop": s.charge_stop, "first": s.first,
        "sell_at": round(s.sell_at, 1), "keep": [round(x, 1) for x in s.keep],
        "windows": [[w.start, w.end, w.soc, w.watts] for w in s.windows],
    }


def with_fast_charging(home: Home, plan: Plan) -> Day:
    """The same day if the charging times ran at full speed."""
    fast = min(plan.setup.charge_w, home.battery_kw * 1000)
    windows = tuple(replace(w, watts=int(fast)) for w in plan.windows)
    return _simulate(home, replace(plan.setup, windows=windows), home.pv)


def _grid_charging(home, setup, need, sun, poor, ceiling, fixed, full_until=None) -> Tuple[Tuple[Window, ...], bool, bool]:
    """
    The charging windows that keep the battery at the needed level, as slow as
    possible so that the 30-minute demand stays low.
    Returns the windows, whether the grid is needed, and whether the ceiling is passed.
    """
    windows: List[Window] = []
    over = False
    start = home.start

    def simulate(extra: Tuple[Window, ...] = ()) -> Day:
        return _simulate(home, replace(setup, windows=tuple(windows) + extra), home.pv_low)

    def falls_short(day: Day, since: float) -> Optional[float]:
        for i in range(max(day.begin, slot_of(since)), slot_of(30)):
            t = hour_of(i)
            if any(a <= t + _EPS < b for a, b in home.outages):
                continue
            if day.soc_at(t) < need[i] - .6:
                return t
        return None

    first_low = falls_short(poor, start)
    if fixed.windows is not None:
        return tuple(fixed.windows), first_low is not None, False
    if first_low is None or not fixed.can_schedule:
        return (), first_low is not None, False

    fastest = int(max(200, min(setup.charge_w, home.battery_kw * 1000, (home.limit_kw - .3) * 1000)))

    def pick(begin: float, end: float, soc: float, late: bool) -> Tuple[Window, float]:
        best = None
        for watts in range(200, fastest + 1, 100):
            window = Window(begin, end, soc, watts)
            day = simulate((window,))
            hit = day.soc_at(end) >= soc - .6
            if hit and late:            # give the sun as long as possible
                a, b = 0, slot_of(end) - slot_of(begin)
                while b - a > 1:
                    mid = (a + b) // 2
                    if simulate((replace(window, start=begin + mid * STEP),)).soc_at(end) >= soc - .6:
                        a = mid
                    else:
                        b = mid
                window = replace(window, start=begin + a * STEP)
                day = simulate((window,))
            inside = [day.grid_in[i - day.begin] for i in range(slot_of(window.start), slot_of(end))
                      if any(w.start <= hour_of(i) < w.end for w in (*windows, window))]
            demand = max([day.demand_kw, watts / 1000] + inside + [
                day.grid_in[i - day.begin] for w in windows for i in range(slot_of(w.start), slot_of(w.end))])
            level, fits = day.soc_at(end), demand <= ceiling + .01
            if best is None:
                better = True
            else:
                b_window, b_hit, b_demand, b_level = best
                b_fits = b_demand <= ceiling + .01
                if hit != b_hit:
                    better = hit
                elif fits:
                    better = True
                else:
                    better = not b_fits and (demand < b_demand - .01 if hit else level > b_level + .3)
            if better:
                best = (window, hit, demand, level)
        window, _, demand, _ = best
        return window, demand

    def trim(window: Window) -> Window:
        day = simulate((window,))
        for i in range(day.begin, SLOTS):
            end = hour_of(i + 1)
            if window.start < end <= window.end and day.soc[i - day.begin] >= window.soc - .6:
                return replace(window, end=end)
        return window

    def level_for(begin: float, end: float) -> float:
        return min(setup.charge_stop, math.ceil(max(need[slot_of(begin):max(slot_of(end), slot_of(begin) + 1)]) - _EPS))

    # Already too low, or at sunset within the hour: charge now, but only to what is
    # needed before the sun can help.
    sunset_near = sun[1] is not None and sun[1] - 1 <= start < sun[1] and first_low <= sun[1] + .01
    if first_low <= start + .01 or sunset_near:
        if full_until:
            end = full_until
        elif sun[0] is None:
            end = EVENING[0] if start < EVENING[0] - 1 else min(30, max(start + 1, sun[2]))
        elif start < sun[1] - 1:
            end = max(sun[0], start + STEP) if start <= sun[0] else min(sun[1], start + 4)
        else:
            end = min(30, max(start + 1, sun[2]))
        if end > start:
            window, demand = pick(start, end, level_for(start, end), False)
            windows.append(trim(window))
            over |= demand > ceiling + .01
    # Then let the sun try, and top up as late as possible before dusk.
    begin = windows[0].end if windows else start
    low = falls_short(simulate(), begin)
    if low is not None and start + .01 < low <= EVENING[0]:
        end = max(low, begin + STEP)
        window, demand = pick(begin, end, level_for(low, low), True)
        windows.append(window)
        over |= demand > ceiling + .01
    # After an evening outage: again in the night, away from the heavy hours.
    low = falls_short(simulate(), max(EVENING[1], start))
    if low is not None:
        begin = max(low, 23, start, *(w.end for w in windows))
        end = min(30, max(begin + 1, sun[2]))
        if begin < 29.5:
            window, demand = pick(begin, end, level_for(begin, begin), False)
            if simulate((window,)).soc_at(end) > simulate().soc_at(end) + .3:
                windows.append(trim(window))
                over |= demand > ceiling + .01
    return tuple(windows), True, over


# ---- the day in words ------------------------------------------------------------

def timeline(home: Home, plan: Plan) -> List[Dict[str, Any]]:
    """The day until 06:00 tomorrow, one entry for each stretch of the same kind."""
    day, setup, begin = plan.day, plan.setup, plan.day.begin
    last = max(begin + 1, slot_of(30))

    def kind(i: int) -> str:
        t, k = hour_of(i), i - begin
        if any(a <= t + _EPS < b for a, b in home.outages):
            return "outage"
        if any(w.start <= t + _EPS < w.end for w in setup.windows):
            return "grid_charge"
        if day.grid_out[k] > .05:
            return "sell"
        if home.pv[i] >= home.load[i]:
            return "solar"
        return "grid" if day.grid_in[k] > .05 else "battery"

    runs: List[List[Any]] = []
    for i in range(begin, min(last, SLOTS)):
        k = kind(i)
        if runs and runs[-1][0] == k:
            runs[-1][2] = i + 1
        else:
            runs.append([k, i, i + 1])
    # Fold anything shorter than an hour into a neighbour.
    solid = ("outage", "grid_charge")
    j = 0
    while j < len(runs):
        k, a, b = runs[j]
        before = runs[j - 1] if j and runs[j - 1][0] not in solid else None
        after = runs[j + 1] if j + 1 < len(runs) and runs[j + 1][0] not in solid else None
        if b - a >= 4 or k in solid or not (before or after):
            j += 1
            continue
        if before:
            before[2] = b
        else:
            after[1] = a
        runs.pop(j)
        j = max(1, j)
        while j < len(runs) and runs[j - 1][0] == runs[j][0]:
            runs[j - 1][2] = runs.pop(j)[2]
        j = max(0, j - 1)

    rows = []
    for k, a, b in runs:
        s0, s1 = round(day.soc_at(hour_of(a))), round(day.soc[b - 1 - begin])
        level = (f"Battery stays at {s1}%." if s0 == s1 else
                 f"Battery {s0}% {'up' if s1 > s0 else 'down'} to {s1}%.")
        if k == "outage":
            title, text = "Expected outage", f"The home runs on the battery. {level}"
        elif k == "grid_charge":
            window = next(w for w in setup.windows if w.start <= hour_of(a) + _EPS < w.end)
            if s0 >= window.soc - .6:
                title = "Grid charging on standby"
                text = f"Only used if the battery is below {window.soc:g}%. {level}"
            else:
                title = "Grid helps charge the battery"
                text = f"At most {round(window.watts / 1000, 1):g} kW, and it stops at {window.soc:g}%. {level}"
        elif k == "sell":
            title, text = "Solar runs the home and the extra is sold", f"At most {home.export_kw:g} kW is sold. {level}"
        elif k == "solar":
            title, text = "Solar runs the home", ("Spare solar charges the battery. " if s1 > s0 else "") + level
        elif k == "grid":
            title, text = "The grid runs the home", f"The battery rests and is kept for an outage. {level}"
        else:
            sunny = any(home.pv[i] > .3 for i in range(a, b))
            title, text = "Solar and battery run the home" if sunny else "The battery runs the home", level
        rows.append({"kind": k, "start": clock(hour_of(a)), "end": clock(hour_of(b)), "title": title, "text": text})
    return rows
