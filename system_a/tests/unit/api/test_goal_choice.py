"""Choosing a goal starts the days of suggestions and sends nothing."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from system_a.app.api.v1 import goals as api

FIRST = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _uow(stored=None):
    uow = AsyncMock()
    uow.inverter_goals = MagicMock(get=AsyncMock(return_value=stored))
    return uow


@pytest.fixture
def access(monkeypatch):
    check = AsyncMock(return_value=(NS(), "powdrive"))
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
    stored = NS(goal="self", save_for_peak=True, started_at=FIRST, baseline={"a": 1}, released={})
    await api.choose_goal(uuid4(), api.ChooseRequest(goal="care"), NS(id=uuid4()), _uow(stored))
    assert (stored.goal, stored.save_for_peak, stored.started_at) == ("care", False, FIRST)
    assert stored.baseline == {"a": 1}


@pytest.mark.asyncio
async def test_a_goal_the_inverter_cannot_have_is_refused(access):
    access.return_value = (NS(), "voltronic")
    with pytest.raises(HTTPException) as refused:
        await api.choose_goal(uuid4(), api.ChooseRequest(goal="sell"), NS(id=uuid4()), _uow())
    assert refused.value.status_code == 422
