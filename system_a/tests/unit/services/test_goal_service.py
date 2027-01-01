"""What is known about a home, and the plan made from it."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from system_a.app.application.services import goal_service as service
from system_a.app.application.services import goal_settings as gs
from system_a.app.domain.entities.net_metering import TouConfig, TouWindow

PKT = ZoneInfo("Asia/Karachi")
NOW = datetime(2027, 1, 10, 9, 5, tzinfo=PKT)


def _hours(days, watts):
    first = NOW.replace(hour=0, minute=0) - timedelta(days=days)
    return {first + timedelta(hours=h): float(watts(h // 24, h % 24)) for h in range(days * 24)}


def _system_b(hours):
    return NS(get_hourly_averages=AsyncMock(return_value=hours))


@pytest.mark.asyncio
async def test_solar_inputs_are_added_and_a_poor_day_is_lower():
    sun = _hours(8, lambda day, hour: (400 if day % 4 == 0 else 1000) if 8 <= hour < 16 else 0)
    system_b = _system_b({"load_w": _hours(8, lambda d, h: 500), "pv1_power_w": sun, "pv2_power_w": sun})
    p = await service.read_profile(system_b, uuid4(), NOW, 5, 24)
    assert (p.days, p.load[0][12], p.pv[12], p.pv[2]) == (8, .5, 2.0, 0)
    assert p.pv_low[12] == .8
    assert system_b.get_hourly_averages.await_count == 2      # home use and solar


@pytest.mark.asyncio
async def test_a_stored_solar_total_is_used_instead_of_the_inputs():
    system_b = _system_b({"load_power_w": _hours(4, lambda d, h: 300), "pv_total_w": _hours(4, lambda d, h: 900),
                          "pv1_power_w": _hours(4, lambda d, h: 500)})
    p = await service.read_profile(system_b, uuid4(), NOW, 5, 24)
    assert (p.load[2][3], p.pv[3]) == (.3, .9)


@pytest.mark.asyncio
async def test_a_home_on_the_backup_output_counts_in_full():
    total = {t: w for t, w in _hours(8, lambda d, h: 1400).items() if t.hour != 5}
    system_b = _system_b({"load_w": _hours(8, lambda d, h: 50), "total_load_w": total})
    p = await service.read_profile(system_b, uuid4(), NOW, 5, 24)
    assert (p.load[0][12], p.load[0][5]) == (1.4, .05)        # an hour without the total keeps the main output
    asked = [m for call in system_b.get_hourly_averages.await_args_list for m in call.args[1]]
    assert "total_load_w" in asked


@pytest.mark.asyncio
async def test_a_typical_day_until_there_is_history():
    p = await service.read_profile(_system_b({"load_w": _hours(2, lambda d, h: 5000)}), uuid4(), NOW, 5, 24)
    assert p.days == 0 and sum(p.load[4]) == pytest.approx(24)


def _weekend(d, h):
    day = (NOW - timedelta(days=1)).date() - timedelta(days=55 - d)
    return 2000 if day.weekday() >= 5 else 500


@pytest.mark.asyncio
async def test_home_use_is_learned_for_each_weekday_after_two_weeks():
    p = await service.read_profile(_system_b({"load_w": _hours(56, _weekend)}), uuid4(), NOW, 5, 24)
    assert p.load[2][12] == .5
    assert (2.0 * 8 + .5 * 2) / 10 <= p.load[6][12] <= 2.0     # eight Sundays outweigh the average
    p = await service.read_profile(_system_b({"load_w": _hours(10, lambda d, h: _weekend(d + 46, h))}), uuid4(), NOW, 5, 24)
    assert p.load[2] == p.load[6]


def test_outages_are_joined_and_past_ones_left_out():
    prediction = NS(predictions=[NS(start_hour_pkt=a, end_hour_pkt=a + 2) for a in (8, 18, 20)])
    assert service.expected_outages(prediction, 10) == [(18, 22)]
    assert service.expected_outages(prediction, 25) == []
    assert service.expected_outages(None, 6) == []


def _site(**config):
    return NS(timezone="Asia/Karachi", configuration=NS(**{**dict(
        inverter_capacity_kw=8, system_capacity_kw=10, battery_capacity_kwh=15, sanctioned_load_kw=6, minimum_demand_pct=None,
        net_metering_enabled=False), **config}))


def _preview(values=None, site=None, last_writes=None, stored=None, soc=60, age=30, unread=(), goal_peak=False, **kwargs):
    at = (NOW - timedelta(seconds=age)).isoformat()
    return service.preview(
        device=NS(id=uuid4()), site=site or _site(), site_inverters=1, family=gs.SENERGY, goal="self",
        save_for_peak=goal_peak, stored=stored, last_writes=last_writes or {}, prediction=None,
        values={k: v for k, v in {"hybrid_work_mode": 0, "max_charge_power": 5000, "capacity_of_charger_end_soc_": 100,
                "capacity_of_discharger_end_eod_": 10, "maximum_feed_in_grid_power": 12000, "grid_charge": 1,
                "battery_ah_ah_": 300, "grid_tied_stop_discharge_soc": 10, **(values or {})}.items() if k not in unread},
        telemetry={"timestamp": at, "battery": {"soc_pct": soc, "voltage_v": 50}}, now=NOW,
        system_b=_system_b({"load_w": _hours(8, lambda d, h: 500),
                            "pv1_power_w": _hours(8, lambda d, h: 3000 if 8 <= h < 16 else 0)}), **kwargs)


@pytest.mark.asyncio
async def test_preview_lists_only_what_differs():
    plan = await _preview()
    changes = {c["group"]: c for c in plan["changes"]}
    assert changes["export"]["settings"] == {"maximum_feed_in_grid_power": 6000} and changes["export"]["by"] == "site"
    assert changes["windows"]["settings"] == {"grid_charge": 0}
    assert "strategy" not in changes
    assert plan["timeline"][0]["start"] == "09:00"
    assert any("8 days of history" in n for n in plan["notes"])


@pytest.mark.asyncio
async def test_a_group_with_an_unread_setting_is_left_out_whole():
    plan = await _preview(unread=("grid_charge",))
    assert "windows" not in [c["group"] for c in plan["changes"]]
    assert any("left out: No grid charging" in n for n in plan["notes"])


@pytest.mark.asyncio
async def test_preview_leaves_a_value_set_by_a_person():
    write = {"value": 12000, "at": "2027-01-09T00:00:00+00:00", "confirmed": True, "params": {"source": "user"}}
    plan = await _preview(last_writes={"maximum_feed_in_grid_power": write})
    assert plan["fixed"] == [{"group": "export", "keys": ["maximum_feed_in_grid_power"], "by": "user"}]
    assert "export" not in [c["group"] for c in plan["changes"]]


@pytest.mark.asyncio
async def test_small_differences_of_the_same_goal_are_not_written_again():
    written = {"maximum_feed_in_grid_power": 6000, "grid_charge": 0, "max_charge_power": 4800, "grid_tied_stop_discharge_soc": 76}
    writes = {k: {"value": v, "at": "2027-01-09T00:00:00+00:00", "confirmed": True,
                  "params": {"source": "goal", "goal": "Maximise self-sufficiency"}} for k, v in written.items()}
    stored = NS(baseline={"max_charge_power": 5000}, released={})
    assert (await _preview(written, last_writes=writes, stored=stored))["changes"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    dict(age=3600), dict(soc=0),
    dict(site=_site(battery_capacity_kwh=None), values={"battery_ah_ah_": 0})])
async def test_no_plan_without_the_facts_it_needs(case):
    with pytest.raises(service.GoalError):
        await _preview(**case)


@pytest.mark.asyncio
async def test_the_plan_uses_the_weekday_of_today_and_tomorrow(monkeypatch):
    seen = {}
    real = service.make_plan
    monkeypatch.setattr(service, "make_plan", lambda home, *a: seen.setdefault("home", home) and real(home, *a))
    monkeypatch.setattr(service, "read_profile", AsyncMock(return_value=service.DayProfile(
        [[d + 1.0] * 24 for d in range(7)], [0.0] * 24, [0.0] * 24, 20)))
    plan = await _preview()                                   # a Sunday
    load = seen["home"].load
    assert (load[service.SLOTS - 1], load[20]) == (1.0, 7.0)
    assert plan["usual"] == {"weekday": "Sunday", "by_weekday": True, "load_kw": [7.0] * 24}


@pytest.mark.asyncio
async def test_what_the_plan_does_to_the_highest_demand():
    async def text(kw, **kwargs):
        return (await _preview(demand={"kw": kw, "earlier": []}, **kwargs))["demand"]
    assert (await text(5.0))["text"].startswith("Today adds no new peak")
    assert "at least 1.5 kW anyway" in (await text(None))["text"]
    needy = await text(4.0, soc=12, values={"grid_charge": 0}, site=_site(battery_capacity_kwh=10))
    assert needy["today_kw"] <= 4.0 and needy["limit_kw"] == 6


@pytest.mark.asyncio
async def test_the_minimum_billed_demand_is_that_of_the_site():
    for pct, text in ((None, "1.5 kW anyway, 25%"), (50, "3.0 kW anyway, 50%"), (0, "which the home")):
        plan = await _preview(demand={"kw": None, "earlier": []}, site=_site(minimum_demand_pct=pct))
        assert text in plan["demand"]["text"], pct


@pytest.mark.asyncio
async def test_peak_hours_are_those_of_the_tariff():
    def billing(*windows):
        return NS(tou_config=TouConfig([TouWindow(*w) for w in windows]))
    assert service.peak_hours(None) == (18, 22)
    assert service.peak_hours(billing((17, 21))) == (17, 21)
    assert service.peak_hours(billing((6, 9), (19, 23))) == (19, 23)
    assert service.peak_hours(billing()) is service.peak_hours(billing((22, 6))) is None

    async def why(peak):
        return " ".join((await _preview(goal_peak=True, peak=peak))["why"])
    assert "from 19:00, when power costs most" in await why((19, 23))
    assert "power costs most" not in await why(None)
