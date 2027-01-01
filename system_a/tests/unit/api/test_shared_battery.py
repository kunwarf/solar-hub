"""Inverters on one battery: who may be put together, and a plan goes to all or to none."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from system_a.app.api.v1 import goals as api
from system_a.app.domain.entities.device import DeviceType
from system_a.app.infrastructure.database.models.inverter_goal_model import InverterGoalModel

USER = NS(id=uuid4(), full_name="Owner")


class Site:
    def __init__(self, monkeypatch, *makers):
        self.id = uuid4()
        self.devices = [NS(id=uuid4(), name=f"Inverter {i}", serial_number=f"S{i}", manufacturer=m, site_id=self.id,
                           device_type=DeviceType.INVERTER) for i, m in enumerate(makers)]
        self.ids, self.rows, self.sent, self.silent, self.dropped = [d.id for d in self.devices], {}, [], set(), set()
        uow = self.uow = AsyncMock()
        uow.devices.get_by_id = AsyncMock(side_effect=lambda i: next((d for d in self.devices if d.id == i), None))
        uow.devices.get_by_site_id = AsyncMock(return_value=self.devices)
        uow.sites.get_by_id = AsyncMock(return_value=NS(id=self.id, timezone="Asia/Karachi"))
        uow.inverter_goals = MagicMock(
            get=AsyncMock(side_effect=self.rows.get), add=lambda r: self.rows.__setitem__(r.device_id, r),
            others=AsyncMock(side_effect=lambda i: [r for r in self.rows.values() if r.shares_with == i]),
            day=AsyncMock(return_value=None))
        now = datetime.now(timezone.utc)
        self.cache = NS(get_telemetry=AsyncMock(side_effect=lambda s: {
            "timestamp": (now - timedelta(hours=s in self.silent)).isoformat()}))

        async def send(device, changes, *args, **kwargs):
            self.sent.append((device.id, changes))
            return api.UpdateSettingsResponse(command_id=f"c{len(self.sent)}", status="pending", message="")

        async def read(system_b, device, keys):
            assert keys
            return None if device.serial_number in self.dropped else {"values": {}, "read_only": []}
        monkeypatch.setattr(api, "read_settings", read)
        monkeypatch.setattr(api, "check_device_access", AsyncMock())
        monkeypatch.setattr(api, "send_settings", send)
        monkeypatch.setattr(api, "get_settings", lambda: NS(may_send_goal=lambda f, serial: serial != "S9"))
        monkeypatch.setattr(api.site_demand_service, "billing_settings", AsyncMock(return_value=None))

    async def share(self, *numbers, by=0, kwh=30):
        await api.set_shared_battery(
            self.ids[by], api.SharedBatteryRequest(inverters=[self.ids[n] for n in numbers], battery_kwh=kwh), USER, self.uow)

    async def state(self, n):
        return await api.get_goal(self.ids[n], USER, self.uow)


@pytest.fixture
def site(monkeypatch):
    return lambda *makers: Site(monkeypatch, *(makers or ("Senergy", "Senergy", "Senergy", "Powdrive")))


@pytest.mark.asyncio
async def test_together_they_have_one_goal_that_starts_again(site):
    s = site()
    s.rows[s.ids[1]] = InverterGoalModel(device_id=s.ids[1], goal="sell", save_for_peak=False, automatic=True,
                                         started_at=datetime.now(timezone.utc), baseline={"a": 1}, released={}, today_restore={})
    assert [d.id for d in (await s.state(0)).could_share] == s.ids[1:3]          # not the other type
    await s.share(1, 2)
    rows = [s.rows[i] for i in s.ids[:3]]
    assert [r.shares_with for r in rows] == [None, s.ids[0], s.ids[0]]
    assert [(r.goal, r.started_at, r.automatic) for r in rows] == [(None, None, False)] * 3
    assert rows[1].baseline == {"a": 1} and rows[0].battery_kwh == 30 and s.sent == []
    await api.choose_goal(s.ids[2], api.ChooseRequest(goal="care"), USER, s.uow)      # from any of them
    for n in range(3):
        state = await s.state(n)
        assert (state.goal, state.day, [x.id for x in state.shared.inverters]) == ("care", 1, s.ids[:3])
    assert (await s.state(3)).shared is None


@pytest.mark.asyncio
async def test_the_size_can_be_corrected_without_starting_again_and_sharing_can_end(site):
    s = site()
    await s.share(1, 2)
    await api.choose_goal(s.ids[0], api.ChooseRequest(goal="self"), USER, s.uow)
    await s.share(0, 2, by=1, kwh=25)
    assert (s.rows[s.ids[0]].goal, s.rows[s.ids[0]].battery_kwh) == ("self", 25)
    await s.share(kwh=None)
    assert all(r.shares_with is None and r.battery_kwh is None and r.goal is None for r in s.rows.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("others, kwh, code", [((3,), 30, 422), ((1,), None, 422)])
async def test_what_cannot_share(site, others, kwh, code):
    s = site()
    with pytest.raises(HTTPException) as refused:
        await s.share(*others, kwh=kwh)
    assert refused.value.status_code == code and s.rows == {}


@pytest.mark.asyncio
async def test_not_an_inverter_of_another_site_or_battery_and_not_during_today(site):
    s = site("Senergy", "Senergy", "Senergy", "Senergy")
    s.devices[1].site_id = uuid4()
    with pytest.raises(HTTPException) as refused:
        await s.share(1)
    assert refused.value.status_code == 422
    await s.share(3, by=2)
    with pytest.raises(HTTPException) as refused:
        await s.share(3)
    assert refused.value.status_code == 409
    s.rows[s.ids[2]].today_restore = {"a": 1}
    with pytest.raises(HTTPException, match="Just for today"):
        await s.share(by=2, kwh=None)


def _approval(ids, **kwargs):
    return api.ApproveRequest(goal="self", inverters={
        i: {"changes": {"max_charge_power": 1000 + n}, "previous": {"max_charge_power": 5000}} for n, i in enumerate(ids)}, **kwargs)


async def _approve(s, request, n=0):
    return await api.approve_goal(s.ids[n], request, USER, s.uow, MagicMock(), s.cache)


@pytest.mark.asyncio
async def test_an_approved_plan_goes_to_all(site):
    s = site()
    await s.share(1, 2)
    sent = await _approve(s, _approval(s.ids[:3], today="away"), n=1)
    assert s.sent == [(i, {"max_charge_power": 1000 + n}) for n, i in enumerate(s.ids[:3])]
    assert [(x.device_id, x.command_id) for x in sent.inverters] == list(zip(s.ids, ("c1", "c2", "c3")))
    assert all(s.rows[i].today_restore == s.rows[i].baseline == {"max_charge_power": 5000} for i in s.ids[:3])
    assert s.rows[s.ids[0]].today == "away" and s.rows[s.ids[1]].today is None


@pytest.mark.asyncio
async def test_or_to_none(site):
    s = site()
    await s.share(1, 2)
    s.silent = {"S2"}
    with pytest.raises(HTTPException, match="Inverter 2 has not reported"):
        await _approve(s, _approval(s.ids[:3]))
    s.silent, s.dropped = set(), {"S2"}                                            # since the plan was shown
    with pytest.raises(HTTPException, match="Inverter 2 did not answer, so nothing was sent"):
        await _approve(s, _approval(s.ids[:3]))
    s.dropped = set()
    with pytest.raises(HTTPException, match="Load the page again"):
        await _approve(s, _approval(s.ids[:2]))                                    # made before the third was added
    s.devices[1].serial_number = "S9"                                              # not released for sending
    with pytest.raises(HTTPException, match="suggestions only"):
        await _approve(s, _approval(s.ids[:3]))
    assert s.sent == []


@pytest.mark.asyncio
async def test_a_single_inverter_is_approved_as_before(site):
    s = site()
    await _approve(s, api.ApproveRequest(goal="self", changes={"max_charge_power": 1000}, previous={"max_charge_power": 5000}))
    assert s.sent == [(s.ids[0], {"max_charge_power": 1000})]
    with pytest.raises(HTTPException) as refused:
        await _approve(s, api.ApproveRequest(goal="self"))
    assert refused.value.status_code == 422


@pytest.mark.asyncio
async def test_saving_what_is_already_so_changes_nothing(site):
    s = site()
    await s.share(kwh=None)
    assert s.rows == {}
    await s.share(1)
    await api.choose_goal(s.ids[0], api.ChooseRequest(goal="self"), USER, s.uow)
    s.uow.commit.reset_mock()
    await s.share(1)
    assert s.rows[s.ids[0]].goal == "self"
    s.uow.commit.assert_not_awaited()
