"""
The planner gives the same plans as the prototype the owner approved, and
keeps its limits at any time of day.
"""
import json
from pathlib import Path

import pytest

from system_a.app.application.services.goal_planner import FOREVER, Fixed, Home, Window, clock, make_plan, replay, stored_setup, timeline

CASES = json.loads((Path(__file__).parent / "data" / "goal_plans.json").read_text())


def _home(case, start=6, outages=True, **changes):
    i = case["in"]
    begin = i["outS"] + (24 if i["outS"] < 6 else 0)
    values = dict(
        soc=i["soc"], battery_kwh=i["bat"], load=case["load"] + case["load"][:16], pv=case["pv"], pv_low=case["low"],
        outages=[(begin, begin + i["outH"])] if outages and i["outH"] else [], start=start,
        limit_kw=i["sanc"], export_kw=i["sanc"], demand_kw=i["mdi"])
    return Home(**{**values, **changes})


def _plan(case, home, **kwargs):
    goal = case["in"]["goal"]
    return make_plan(home, "self" if goal == "bill" else goal, goal == "bill", **kwargs)


@pytest.mark.parametrize("case", CASES, ids=lambda c: "-".join(str(c["in"][k]) for k in ("goal", "wx", "bat", "soc", "kwh")))
def test_same_plan_as_the_approved_prototype(case):
    plan, want = _plan(case, _home(case)), case["out"]
    assert [[w.start, w.end, w.soc, w.watts] for w in plan.windows] == want["wins"]
    assert (plan.setup.charge_w, plan.reserve, plan.too_low, plan.over_ceiling) == (
        want["chMax"], want["reserve"], want["low"], want["over"])
    assert plan.weakest == (want["h"], want["at"])
    day = plan.day
    assert [day.self_sufficiency, day.bought, day.unused, day.missing, day.demand_kw] == pytest.approx(
        [want[k] for k in ("ss", "imp", "cur", "uns", "m30")], abs=1e-4)


@pytest.mark.parametrize("start", [6, 10.25, 14, 18.5, 22, 26.75, 29.75])
def test_limits_hold_at_any_time_of_day(start):
    for case in CASES:
        home = _home(case, start, outages=False)
        plan = _plan(case, home)
        rows = timeline(home, plan)
        assert (rows[0]["start"], rows[-1]["end"]) == (clock(start), "06:00")
        assert all(a["end"] == b["start"] for a, b in zip(rows, rows[1:]))
        assert all(start <= w.start < w.end <= 34 for w in plan.windows)
        assert all(a.end <= b.start for a, b in zip(plan.windows, plan.windows[1:]))
        assert max(plan.day.grid_in) <= max(home.limit_kw, max(home.load)) + 1e-6
        assert max(plan.day.grid_out) <= home.export_kw + 1e-6


def _low_battery():
    # Weak sun, half-empty battery: the grid is needed.
    return Home(soc=30, battery_kwh=15, load=[1.0] * 112, pv=[.4] * 112, pv_low=[.2] * 112)


def test_every_goal_protects_the_home_first():
    for goal in ("self", "sell", "care"):
        assert make_plan(_low_battery(), goal).windows


def test_enough_sun_buys_nothing_for_the_battery():
    sun = [4.0 if 8 <= 6 + i * .25 < 17 or i >= 104 else 0 for i in range(112)]
    plan = make_plan(Home(soc=70, battery_kwh=30, load=[.5] * 112, pv=sun, pv_low=sun), "self")
    assert plan.windows == () and plan.weakest[0] == FOREVER


def test_a_fixed_reserve_and_windows_are_kept():
    windows = [Window(7, 9, 50, 800)]
    plan = make_plan(_low_battery(), "self", fixed=Fixed(keep=[40.0] * 112, windows=windows))
    assert plan.windows == tuple(windows) and plan.reserve == 40


def test_an_inverter_without_a_schedule_gets_no_windows_and_is_told():
    plan = make_plan(_low_battery(), "self", fixed=Fixed(can_schedule=False))
    assert plan.windows == () and plan.too_low
    assert any("cannot set charging times" in w for w in plan.why)


def test_just_before_sunset_charging_goes_on_into_the_night():
    sun = [2.0 if 8 <= 6 + i * .25 < 17 or i >= 104 else 0 for i in range(112)]
    home = Home(soc=30, battery_kwh=15, load=[.6] * 112, pv=sun, pv_low=sun, start=16.75)
    windows = make_plan(home, "self").windows
    assert windows[0].start == 16.75 and windows[0].end > 18


@pytest.mark.parametrize("today", ["full", "nogrid", "away", "safe"])
@pytest.mark.parametrize("start", [6, 13.5, 19, 27])
def test_just_for_today_keeps_every_limit(today, start):
    for case in CASES:
        home = _home(case, start)
        plan = _plan(case, home, today=today)
        assert all(start <= w.start < w.end <= 34 for w in plan.windows)
        assert max(plan.day.grid_in) <= max(home.limit_kw, max(home.load)) + 1e-6
        assert timeline(home, plan)[-1]["end"] == "06:00"
        if today == "nogrid":
            assert plan.windows == ()


def test_charge_to_100_now_fills_the_battery_and_holds_it():
    home = _low_battery()
    plan = make_plan(home, "care", today="full")
    assert plan.windows[0].start == 6 and plan.windows[0].soc == 100 and plan.setup.charge_stop == 100
    assert plan.day.soc_at(18) > 95


def test_not_today_is_as_safe_as_the_plan_and_sells_nothing_first():
    for case in CASES:
        home = _home(case)
        plan, safe = _plan(case, home), _plan(case, home, today="safe")
        assert safe.setup.first is False
        assert safe.weakest[0] >= plan.weakest[0] - .5 and safe.day.missing <= plan.day.missing + .1
        assert len(set(safe.setup.keep)) == 1


def test_a_stored_plan_gives_the_same_day_again():
    for case in CASES:
        home = _home(case)
        plan = _plan(case, home)
        assert replay(home, json.loads(json.dumps(stored_setup(plan)))).soc == pytest.approx(plan.day.soc, abs=.5)
