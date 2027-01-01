"""Choosing a goal starts the days of suggestions and sends nothing."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from system_a.app.api.v1 import goals as api

FIRST = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _uow(stored=None):
    uow = AsyncMock()
    uow.inverter_goals = MagicMock(get=AsyncMock(return_value=stored), others=AsyncMock(return_value=[]))
    return uow


@pytest.fixture
def access(monkeypatch):
    check = AsyncMock(return_value=(NS(id=uuid4()), "powdrive"))
    monkeypatch.setattr(api, "_inverter", check)
    return check


@pytest.mark.asyncio
async def test_the_first_choice_starts_the_days(access):
    uow, user = _uow(), NS(id=uuid4())
    await api.choose_goal(uuid4(), api.ChooseRequest(goal="self", save_for_peak=True), user, uow)
    stored = uow.inverter_goals.add.call_args.args[0]
    assert (stored.goal, stored.save_for_peak, stored.updated_by) == ("self", True, user.id)
    assert stored.started_at == stored.updated_at and stored.baseline == {}
    assert access.call_args.kwargs == {"require_manage": True}      # not for viewers
    uow.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_another_choice_keeps_the_first_day(access):
    stored = NS(shares_with=None, goal="self", save_for_peak=True, started_at=FIRST, baseline={"a": 1}, released={})
    await api.choose_goal(uuid4(), api.ChooseRequest(goal="care"), NS(id=uuid4()), _uow(stored))
    assert (stored.goal, stored.save_for_peak, stored.started_at) == ("care", False, FIRST)
    assert stored.baseline == {"a": 1}


@pytest.mark.asyncio
async def test_a_goal_the_inverter_cannot_have_is_refused(access):
    access.return_value = (NS(id=uuid4()), "voltronic")
    with pytest.raises(HTTPException) as refused:
        await api.choose_goal(uuid4(), api.ChooseRequest(goal="sell"), NS(id=uuid4()), _uow())
    assert refused.value.status_code == 422


@pytest.fixture
def released(monkeypatch):
    def allow(yes):
        monkeypatch.setattr(api, "get_settings", lambda: NS(may_send_goal=lambda *a: yes))
    return allow


@pytest.mark.asyncio
@pytest.mark.parametrize("days, tested, allowed", [(20, True, True), (14, True, True), (13, True, False), (20, False, False)])
async def test_automatic_needs_14_days_and_the_tested_type(monkeypatch, released, days, tested, allowed):
    released(tested)
    monkeypatch.setattr(api, "_inverter", AsyncMock(return_value=(NS(id=uuid4(), serial_number="S", site_id=uuid4()), "powdrive")))
    monkeypatch.setattr(api, "_note", AsyncMock())
    user = NS(id=uuid4(), full_name="Owner")
    stored = NS(shares_with=None, goal="self", automatic=False, today=None, started_at=datetime.now(timezone.utc) - timedelta(days=days, minutes=1))
    request = api.set_automatic(uuid4(), api.AutomaticRequest(automatic=True), user, _uow(stored))
    if allowed:
        await request
        assert (stored.automatic, stored.automatic_by) == (True, user.id)
    else:
        with pytest.raises(HTTPException) as refused:
            await request
        assert refused.value.status_code == 409 and stored.automatic is False


@pytest.mark.parametrize("families, serials, family, serial, may", [
    ("", "", "powdrive", "A1", False), ("powdrive", "", "powdrive", "A1", True),
    ("", "a1", "powdrive", "A1", True), ("", "a1", "powdrive", "A2", False), ("senergy", "", "powdrive", "", False),
])
def test_who_may_be_sent_to(families, serials, family, serial, may):
    from system_a.app.config import AppSettings
    assert AppSettings.may_send_goal(NS(
        goal_families={x for x in families.split(",") if x}, goal_send_serials=serials), family, serial) is may
