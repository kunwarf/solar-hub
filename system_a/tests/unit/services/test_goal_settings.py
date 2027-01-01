"""Plans become the right settings for each inverter family."""
import pytest

from system_a.app.application.services import goal_settings as gs
from system_a.app.application.services.goal_planner import Home, Window, make_plan


def _current(family, values=None, **kwargs):
    base = {
        gs.POWDRIVE: {
            "battery_mode_source": 1, "battery_shutdown_capacity_pct": 10, "battery_max_charge_current_a": 100,
            "limit_control_function": 2, "solar_sell": 1, "max_export_power_w": 8000, "tou_selling": 0,
            "tou_weekdays": 127, "grid_charge_battery_current_a": 40,
            **{f"prog{n}_time": t for n, t in enumerate((0, 400, 800, 1200, 1600, 2000), 1)},
            **{f"prog{n}_capacity_pct": 20 for n in range(1, 7)}, **{f"prog{n}_power_w": 8000 for n in range(1, 7)},
            **{f"prog{n}_charge_mode": 0 for n in range(1, 7)}},
        gs.SENERGY: {
            "hybrid_work_mode": 0, "max_charge_power": 5000, "capacity_of_charger_end_soc_": 100,
            "capacity_of_discharger_end_eod_": 10, "maximum_feed_in_grid_power": 12000, "grid_charge": 0},
        gs.VOLTRONIC: {"set_output_priority": "utility", "set_max_charging_current": 60},
    }[family]
    return gs.Current(family, {**base, **(values or {})}, 50, 8000, **kwargs)


def _home(**changes):
    values = dict(soc=30, battery_kwh=15, load=[1.0] * 112, pv=[.4] * 112, pv_low=[.2] * 112)
    return Home(**{**values, **changes})


def _wanted(current, goal="self", home=None, limit=6000, net_metering=False):
    home = home or _home()
    plan = make_plan(home, goal, fixed=current.limits(home.start))
    return plan, {x["group"]: x["settings"] for x in gs.wanted(plan, current, limit, net_metering)}


def _programs(s):
    return [(s[f"prog{n}_time"], s[f"prog{n}_capacity_pct"], s[f"prog{n}_charge_mode"]) for n in range(1, 7)]


def test_a_goal_never_wants_a_setting_outside_its_list():
    for family in gs.GROUPS:
        for goal in gs.goals_of(family):
            _, want = _wanted(_current(family), goal)
            for group, settings in want.items():
                assert set(settings) <= set(gs.GROUPS[family][group])
            assert set(gs.keys_to_read(family)) >= gs.goal_keys(family)


@pytest.mark.parametrize("start", [6, 11.5, 17, 23.25, 28])
@pytest.mark.parametrize("soc", [15, 50, 90])
def test_powdrive_programs_say_the_same_as_the_plan(start, soc):
    home = _home(soc=soc, start=start)
    current = _current(gs.POWDRIVE)
    plan, want = _wanted(current, home=home)
    s = want["schedule"]
    times = [t for t, _, _ in _programs(s)]
    assert times == sorted(set(times)), "six rising times"
    assert (s["tou_selling"], s["tou_weekdays"]) == (1, 127)
    # Read back, the programs hold at least the planned reserve and charge in the same hours.
    back = _current(gs.POWDRIVE, s, fixed={"schedule"}).limits(start)
    begin = plan.day.begin
    for i in range(begin, min(112, begin + 96)):
        t = 6 + i * .25
        if t < 30 and not any(w.start <= t < w.end for w in plan.windows):
            assert back.keep[i] >= plan.setup.keep[i] - 1e-6

    def hours(windows):
        return {w.start + k * .25 for w in windows for k in range(int((w.end - w.start) * 4)) if w.start + k * .25 < 30}
    assert hours(plan.windows) <= hours(back.windows)
    assert len(hours(back.windows)) - len(hours(plan.windows)) <= 8


def test_powdrive_keeps_the_generator_setting_of_a_program():
    _, want = _wanted(_current(gs.POWDRIVE, {"prog3_charge_mode": 2}))
    assert want["schedule"]["prog3_charge_mode"] in (2, 3)


def test_powdrive_by_voltage_gets_no_percentages():
    plan, want = _wanted(_current(gs.POWDRIVE, {"battery_mode_source": 0}))
    assert "schedule" not in want and plan.windows == ()


def test_powdrive_sell_first_is_undone_to_what_it_was():
    selling = _current(gs.POWDRIVE, {"limit_control_function": 0}, baseline={"limit_control_function": 1})
    assert _wanted(_current(gs.POWDRIVE), "sell")[1]["strategy"] == {"limit_control_function": 0, "solar_sell": 1}
    assert _wanted(selling)[1]["strategy"] == {"limit_control_function": 1}
    assert "strategy" not in _wanted(_current(gs.POWDRIVE))[1]


def test_senergy_windows_do_not_pass_midnight_and_old_ones_are_cleared():
    s = gs._senergy_windows([Window(9, 12, 60, 900), Window(23, 28.5, 40, 500)], _current(gs.SENERGY))
    assert [(s[f"charge_start_time_{n}"], s[f"charge_end_time_{n}"], s.get(f"charge_power_{n}")) for n in (1, 2, 3)] == [
        (900, 1200, 900), (2300, 2359, 500), (0, 430, 500)]
    assert (s["grid_charge"], s["maximum_grid_charge_power"], s["capacity_of_grid_charger_end"]) == (1, 900, 60)
    assert all(s[f"discharge_{k}_time_{n}"] == 0 for n in (1, 2, 3) for k in ("start", "end"))
    assert gs._senergy_windows([], _current(gs.SENERGY)) == {"grid_charge": 0}


def test_a_goal_never_charges_faster_than_before_and_restores_it():
    before = {"max_charge_power": 3000}
    _, care = _wanted(_current(gs.SENERGY, before), "care")
    assert care["charge_power"]["max_charge_power"] == 2500
    _, after = _wanted(_current(gs.SENERGY, {"max_charge_power": 2500}, baseline=before))
    assert after["charge_power"]["max_charge_power"] == 3000
    assert _wanted(_current(gs.POWDRIVE, {"battery_max_charge_current_a": 73}))[1]["charge_power"] == {
        "battery_max_charge_current_a": 73}


def test_export_is_lowered_to_the_sanctioned_load_and_raised_only_when_allowed():
    def export(value, **kwargs):
        return _wanted(_current(gs.SENERGY, {"maximum_feed_in_grid_power": value}), **kwargs)[1].get("export")
    assert export(12000) == {"maximum_feed_in_grid_power": 6000}
    assert export(0) is None
    assert export(0, net_metering=True) == {"maximum_feed_in_grid_power": 6000}
    assert export(12000, limit=None) is None


def test_voltronic_gets_only_what_works_without_a_schedule():
    _, want = _wanted(_current(gs.VOLTRONIC))
    assert set(want) == {"strategy", "charge_power"} and want["strategy"] == {"set_output_priority": "sbu"}
    assert "sell" not in gs.goals_of(gs.VOLTRONIC)


def _write(value, at="2026-12-30T10:00:00+00:00", confirmed=True, source="user"):
    return {"value": value, "at": at, "confirmed": confirmed, "params": {"source": source}}


def test_what_a_person_or_the_inverter_changed_is_left_alone():
    def fixed(value, write, released=None):
        return gs.fixed_groups(gs.SENERGY, {"max_charge_power": value}, {"max_charge_power": write}, released or {})
    assert fixed(3000, _write(3000)) == {"charge_power": [{"key": "max_charge_power", "by": "user"}]}
    assert fixed(3000, _write(3000, source="goal")) == {}
    assert fixed(2000, _write(3000, source="goal"))["charge_power"][0]["by"] == "device"
    assert fixed(2000, _write(3000, source="goal", confirmed=False)) == {}
    assert fixed(3000, _write(3000), {"charge_power": "2026-12-30T11:00:00+00:00"}) == {}
    assert fixed(3000, _write(3000), {"charge_power": "2026-12-30T09:00:00+00:00"}) != {}
    assert "charge_power" not in _wanted(_current(gs.SENERGY, fixed={"charge_power"}))[1]


def test_families():
    assert [gs.family_of(m) for m in ("Powdrive", "Deye", "SENERGY", "Voltronic Axpert", "Pylontech", None)] == [
        gs.POWDRIVE, gs.POWDRIVE, gs.SENERGY, gs.VOLTRONIC, None, None]


@pytest.mark.parametrize("total, weights", [(500, [1, 1, 1]), (6000, [10, 4, 2]), (100, [5, 5]), (0, [1, 2]), (12345, [3, 3, 1])])
def test_a_split_adds_up_and_is_never_more_than_asked(total, weights):
    parts = gs.split(total, weights)
    assert sum(parts) == total // 100 * 100 and all(p % 100 == 0 and p >= 0 for p in parts)
    assert parts == sorted(parts, reverse=True)


def test_charging_times_of_several_inverters_add_up():
    def one(a, b, watts):
        return gs.Current("senergy", {
            "grid_charge": 1, "time_based_control_enable": 1, "charge_start_time_1": a, "charge_end_time_1": b,
            "charge_power_1": watts, "charger_end_soc_1": 80}, 50, 5000, fixed={"windows"})
    fixed = gs.together([one(1000, 1400, 1000), one(1200, 1600, 2000)], 6)
    assert [(w.start, w.end, w.watts) for w in fixed.windows if w.end <= 24] == [(10, 12, 1000), (12, 14, 3000), (14, 16, 2000)]
    assert fixed.charge_w == 10000
