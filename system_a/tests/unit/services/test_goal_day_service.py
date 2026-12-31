"""The days of an inverter: planned, compared, and sent only where a person allowed it."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from system_a.app.application.services import goal_day_service as service
from system_a.app.application.services.goal_service import GoalError
from system_a.app.infrastructure.database.models.inverter_goal_model import InverterGoalModel

SIX = datetime(2027, 1, 11, 1, 0, tzinfo=timezone.utc)      # 06:00 in Karachi, a Monday
DAY = date(2027, 1, 11)
SETUP = {"floor": 10, "charge_w": 5000, "charge_stop": 100, "first": False, "sell_at": 100,
         "keep": [30] * 112, "windows": [[14, 18, 80, 3000]]}


def plan_of(goal="self", today=None, start=6.0, changes=None):
    n = int((30 - start) * 4)
    hours = [None if h + 1 <= start else 1.0 for h in range(6, 30)]
    return {
        "expected": {
            "start": start, "battery_kwh": 10, "share": 1, "limit_kw": 5, "export_kw": 0, "battery_kw": 5,
            "load": hours, "pv": [None if h is None else 2.0 if i < 11 else 0 for i, h in enumerate(hours)],
            "grid": [None if h is None else 0 for h in hours], "soc": [None if h is None else 60 for h in hours],
            "level": [60.0] * n, "outages": [], "missing": 0, "steps": [[18.0, 50], [22.0, 40], [26.0, 30]],
            "setup": deepcopy(SETUP), "demand_kw": 1.0, "guard_kw": 2.0},
        "goal": goal, "save_for_peak": False, "today": today, "planned_at": "x", "headline": "", "level": "good",
        "timeline": [], "why": [], "notes": [], "facts": {}, "fixed": [], "reason": "because",
        "changes": changes if changes is not None else [
            {"group": "charge_power", "text": "Slower.", "by": "goal", "settings": {"max_charge_power": 2000}},
            {"group": "windows", "text": "At night.", "by": "goal", "settings": {"grid_charge": 1, "charge_power_1": 3}}],
    }


class Home:
    def __init__(self, monkeypatch, automatic=True, may_send=True, family="senergy"):
        self.device = NS(id=UUID(int=4), serial_number="SN1", manufacturer=family, site_id=uuid4(), organization_id=uuid4())
        self.person = NS(id=uuid4(), email="a@b.c", is_active=True)
        self.stored = InverterGoalModel(
            device_id=self.device.id, goal="self", save_for_peak=False, automatic=automatic, updated_by=self.person.id,
            automatic_by=self.person.id, baseline={}, released={}, today_restore={}, updated_at=SIX)
        self.rows, self.log, self.saves, self.outages, self.writes = {}, [], [], [], []
        self.soc, self.demand, self.reads, self.plan, self.failing = 60, 0.5, 0, None, set()
        self.can_manage = True
        self.held = {"max_charge_power": 5000, "grid_charge": 0, "charge_power_1": 5, "maximum_grid_charge_power": 3000}
        self.answers = True

        async def read(system_b, device, keys):
            self.reads += 1
            return {"values": dict(self.held), "read_only": ["charge_power_1"]} if self.answers else None

        async def save(system_b, device, settings, user, **origin):
            self.saves.append((settings, origin))
            saved = {k: v for k, v in settings.items() if k not in self.failing}
            self.held.update(saved)
            return {"saved": saved, "failed": {k: "no" for k in settings if k in self.failing}}

        async def make(*args, **kwargs):
            if self.plan is GoalError:
                raise GoalError("no battery")
            today, local = args[9], args[10]
            hour = (local - service.day_start(service.day_of(local), local.tzinfo)).total_seconds() / 3600 + 6
            return self.plan or plan_of(args[6], today, hour // .25 * .25)

        monkeypatch.setattr(service, "read_settings", read)
        monkeypatch.setattr(service, "save_settings", save)
        monkeypatch.setattr(service, "make_preview", make)
        monkeypatch.setattr(service, "get_settings", lambda: NS(may_send_goal=lambda *a: may_send))

    async def at(self, hours):
        now = SIX + timedelta(hours=hours - 6)
        goals = MagicMock()
        goals.get = AsyncMock(return_value=self.stored)
        goals.day = AsyncMock(side_effect=lambda i, d: self.rows.get(d))
        goals.add = lambda row: self.rows.__setitem__(row.day, row) if hasattr(row, "day") else setattr(self, "stored", row)
        goals.unfinished = AsyncMock(side_effect=lambda i, before: [r for d, r in self.rows.items() if d < before and not r.result])
        goals.log = AsyncMock(side_effect=lambda i, d, t, text, kind="info": self.log.append((d, kind, text)))
        uow = MagicMock(commit=AsyncMock(), inverter_goals=goals)
        uow._session.refresh = AsyncMock()
        uow.devices.get_by_id = AsyncMock(return_value=self.device)
        uow.sites.get_by_id = AsyncMock(return_value=NS(id=self.device.site_id, timezone="Asia/Karachi"))
        uow.users.get_by_id = AsyncMock(return_value=self.person)
        uow.organizations.get_by_id = AsyncMock(return_value=NS(can_manage_devices=lambda i: self.can_manage))
        uow.grid_outages.get_active_outage = AsyncMock(
            return_value=next((o for o in self.outages if o.ended_at is None), None))
        uow.grid_outages.get_recent = AsyncMock(return_value=[o for o in self.outages if o.ended_at])
        start = SIX
        real = {"load_w": 1000, "pv_total_w": 1500, "grid_w": 100, "battery_soc_pct": 55}
        system_b = MagicMock(
            get_import_demand=AsyncMock(return_value={"demand_kw": self.demand}),
            get_setting_changes=AsyncMock(return_value={"last_writes": self.writes}),
            get_hourly_averages=AsyncMock(return_value={
                k: {start + timedelta(hours=h): v for h in range(24)} for k, v in real.items()}))
        cache = NS(get_telemetry=AsyncMock(return_value={"timestamp": now.isoformat(), "battery": {"soc_pct": self.soc, "voltage_v": 50}}))
        await service.InverterDay(uow, system_b, cache, now).check(self.device.id)
        return self.rows.get(service.day_of(now.astimezone(service.zone_of(NS(timezone="Asia/Karachi")))))

    def said(self, words):
        return any(words in text for _, _, text in self.log)


@pytest.fixture
def home(monkeypatch):
    return lambda **kw: Home(monkeypatch, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic, may_send", [(False, True), (True, False)])
async def test_only_a_suggestion_without_the_owner_or_without_the_tested_type(home, automatic, may_send):
    h = home(automatic=automatic, may_send=may_send)
    row = await h.at(6)
    assert (row.how, h.saves, h.reads) == ("suggested", [], 1)
    for hour in (7, 9, 12, 20):
        await h.at(hour)
    assert (h.saves, h.reads, row.updates) == ([], 1, 0)      # one read a day


@pytest.mark.asyncio
async def test_an_inverter_without_a_goal_gets_suggestions_too(home):
    h = home()
    h.stored = None
    row = await h.at(6)
    assert (row.goal, row.how, h.saves) == ("self", "suggested", [])


@pytest.mark.asyncio
async def test_automatic_sends_whole_groups_only_and_remembers_the_first_values(home):
    h = home()
    row = await h.at(6)
    assert [s for s, _ in h.saves] == [{"max_charge_power": 2000}]      # charge_power_1 is read-only: its group waits
    assert h.saves[0][1]["source"] == "goal" and h.saves[0][1]["goal"] == "Maximise self-sufficiency"
    assert (row.how, row.writes, h.stored.baseline) == ("automatic", {"max_charge_power": 1}, {"max_charge_power": 5000})


@pytest.mark.asyncio
async def test_switching_automatic_on_sends_also_after_an_approved_plan(home):
    h = home(automatic=False)
    row = await h.at(6)
    row.how = "approved"
    h.stored.automatic, h.stored.automatic_at = True, SIX + timedelta(minutes=5)
    await h.at(6.1)
    assert row.how == "automatic" and len(h.saves) == 1
    await h.at(6.2)
    assert len(h.saves) == 1


@pytest.mark.asyncio
async def test_pause_and_a_person_who_lost_access_stop_everything(home):
    h = home()
    h.stored.today, h.stored.today_until = "pause", SIX + timedelta(hours=24)
    await h.at(6)
    assert h.saves == [] and h.said("paused")
    h = home()
    h.can_manage = False
    await h.at(6)
    assert h.saves == [] and h.stored.automatic is False


@pytest.mark.asyncio
async def test_off_plan_needs_30_minutes_and_is_limited(home):
    h = home()
    row = await h.at(6)
    h.soc = 45
    await h.at(7)
    h.soc = 58
    await h.at(7.2)
    assert row.off_plan_since is None                               # a short cloud changes nothing
    h.soc = 45
    await h.at(7.4)
    await h.at(7.8)
    assert row.updates == 0
    await h.at(7.95)
    assert row.updates == 1 and h.said("away from the plan")
    for i in range(200):
        await h.at(8 + i / 10)
    assert row.updates <= service.MAX_PLANS
    assert max(row.writes.values()) <= service.MAX_WRITES


@pytest.mark.asyncio
async def test_after_an_outage_the_grid_has_to_be_steady(home):
    h = home()
    row = await h.at(6)
    cut = NS(started_at=SIX + timedelta(hours=2), ended_at=None)
    h.outages = [cut]
    await h.at(9)
    assert row.updates == 0
    cut.ended_at = SIX + timedelta(hours=4)
    await h.at(10.05)
    assert row.updates == 0
    await h.at(10.2)
    assert row.updates == 1 and h.said("The grid is back")


@pytest.mark.asyncio
async def test_senergy_gets_the_steps_of_the_night(home):
    h = home()
    row = await h.at(6)
    for hour in (17.9, 18.05, 18.3, 22.1, 22.4):
        await h.at(hour)
    assert row.updates == 2
    h = home(family="powdrive")
    row = await h.at(6)
    await h.at(18.05)
    assert row.updates == 0


@pytest.mark.asyncio
async def test_charging_is_slowed_before_the_bill_goes_up(home):
    h = home()
    row = await h.at(6)
    row.latest["setup"]["windows"] = [[6, 18, 80, 3000]]
    h.saves.clear()
    await h.at(7)
    assert h.saves == []
    h.demand = 3.0                                     # 1 kW over the ceiling of 2
    row.latest["fixed"] = ["windows"]
    await h.at(7.05)
    assert h.saves == []                               # what a person set stays
    row.latest["fixed"] = []
    await h.at(7.1)
    assert h.saves[0][0] == {"maximum_grid_charge_power": 1900}
    await h.at(7.2)
    assert len(h.saves) == 1                           # at most every 10 minutes


@pytest.mark.asyncio
async def test_a_failed_save_or_read_waits_30_minutes_and_tells(home):
    h = home()
    h.failing = {"max_charge_power"}
    row = await h.at(6)
    assert row.how == "suggested" and h.said("not saved")
    await h.at(6.3)
    assert len(h.saves) == 1
    h.failing = set()
    await h.at(6.55)
    assert len(h.saves) == 2 and row.how == "automatic"
    h = home()
    h.answers = False
    assert await h.at(6) is None
    h.answers = True
    assert await h.at(6.2) is None
    assert await h.at(6.6)


@pytest.mark.asyncio
async def test_just_for_today_ends_by_itself_and_puts_the_settings_back(home):
    h = home(automatic=False)
    await h.at(6)
    h.stored.today, h.stored.today_until = "away", SIX + timedelta(hours=24)
    h.stored.today_restore = {"max_charge_power": 5000, "grid_charge": 0}
    h.writes = [{"key": "max_charge_power", "value": 2000, "confirmed": True, "at": SIX.isoformat(), "params": {"source": "goal"}},
                {"key": "grid_charge", "value": 1, "confirmed": True, "at": SIX.isoformat(), "params": {"source": "user"}}]
    await h.at(20)
    assert h.saves == []
    await h.at(30.1)
    assert [s for s, _ in h.saves] == [{"max_charge_power": 5000}]          # what a person set since then stays
    assert h.stored.today is None and h.stored.today_restore == {}


@pytest.mark.asyncio
async def test_a_new_goal_is_what_the_day_is_compared_with(home):
    h = home(automatic=False)
    row = await h.at(6)
    h.stored.goal = "care"
    await h.at(9)
    assert row.goal == "care" and row.plan["start"] == 9


@pytest.mark.asyncio
async def test_the_day_is_compared_the_next_morning(home):
    h = home(automatic=False)
    h.outages = [NS(started_at=SIX + timedelta(hours=13), ended_at=SIX + timedelta(hours=15))]
    row = await h.at(6)
    await h.at(30.2)
    assert row.result is None                                # the last hour is not averaged yet
    await h.at(30.6)
    r = row.result
    assert r["complete"] and r["cuts"] == [[19, 21]]
    assert r["actual"] == {"own": 90, "load": 24.0, "pv": 36.0, "bought": 2.4, "low": 55, "demand": .5}
    assert r["expected"]["own"] == 100 and r["off"]["load"] == 0
    assert 0 <= r["with_plan"] <= 100


def test_a_day_without_enough_readings_is_not_compared():
    plan = plan_of()["expected"]
    some = [1.0] * 10 + [None] * 14
    r = service.compare(plan, "suggested", {"load": some, "pv": some, "grid": some, "soc": some}, [], None)
    assert r["complete"] is False and r["with_plan"] is None
    nothing = [None] * 24
    assert "actual" not in service.compare(plan, "automatic", dict.fromkeys(("load", "pv", "grid", "soc"), nothing), [], None)


@pytest.mark.asyncio
async def test_an_inverter_that_cannot_be_planned_is_left_alone(home):
    h = home()
    h.plan = GoalError
    assert await h.at(6) is None
    assert h.stored.retry_at and h.saves == []
