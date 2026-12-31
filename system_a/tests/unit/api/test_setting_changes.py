"""
The change history says who changed which setting, without giving away emails.
"""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from system_a.app.api.v1.device_commands import get_setting_changes

AT = "2026-12-30T10:00:00+00:00"


def _save(params, results=None, status="completed", error=None):
    return {"id": str(uuid4()), "status": status, "created_at": AT, "completed_at": AT,
            "params": params, "result": {"results": results} if results else None, "error_message": error}


async def _history(saves, last_writes=(), member=True):
    me = MagicMock(id=uuid4(), email="me@example.com", full_name="Me Myself")
    colleague = MagicMock(id=uuid4(), email="colleague@example.com", full_name="Sam Lee")
    uow = AsyncMock()
    uow.devices.get_by_id.return_value = MagicMock(organization_id=uuid4(), site_id=uuid4())
    uow.organizations.is_member.return_value = member
    uow.organizations.get_by_id.return_value = MagicMock(is_member=MagicMock(return_value=member))
    uow.users.get_by_id.side_effect = lambda i: colleague if i == colleague.id else None
    ids = {"me": str(me.id), "colleague": str(colleague.id), "gone": str(uuid4())}
    system_b = AsyncMock()
    system_b.get_setting_changes.return_value = {
        "saves": [_save(**{**s, "params": {**s["params"], "updated_by": ids.get(s["params"].get("updated_by"))}})
                  for s in saves],
        "has_more": False,
        "last_writes": [{**w, "at": AT, "params": {"updated_by": ids[w["by"]]}} for w in last_writes],
    }
    return await get_setting_changes(
        device_id=uuid4(), limit=20, offset=0, current_user=me, uow=uow, system_b_client=system_b)


def _result(status="saved", changed=True, **values):
    return {"status": status, "changed": changed, "previous": 1, "requested": 2, "value": 2, "error": None, **values}


@pytest.mark.asyncio
async def test_authors_are_names_and_never_emails():
    saves = [
        {"params": {"updated_by": who, "updated_by_email": f"{who}@example.com"}, "results": {"a": _result()}}
        for who in ("me", "colleague", "gone")
    ]
    history = await _history(saves, [{"key": "a", "value": 2, "confirmed": True, "by": "me"}])
    assert [(s.author.name, s.author.is_me) for s in history.saves] == [
        ("Me Myself", True), ("Sam Lee", False), (None, False)]
    assert history.last_writes["a"].author.is_me and history.last_writes["a"].value == 2
    assert "@" not in history.model_dump_json()


@pytest.mark.asyncio
async def test_a_goal_is_shown_with_its_reason():
    history = await _history([{
        "params": {"source": "goal", "goal": "Outage protection", "reason": "Outage expected at 18:00"},
        "results": {"a": _result()}}])
    author = history.saves[0].author
    assert (author.source, author.name, author.reason) == ("goal", "Outage protection", "Outage expected at 18:00")


@pytest.mark.asyncio
async def test_values_the_inverter_already_had_are_not_changes():
    history = await _history([
        {"params": {"updated_by": "me"}, "results": {"a": _result(changed=False)}},
        {"params": {"updated_by": "me"}, "results": {"a": _result(changed=False), "b": _result("rejected")}},
    ])
    assert [[(c.key, c.status) for c in s.changes] for s in history.saves] == [[("b", "rejected")]]


@pytest.mark.asyncio
async def test_a_save_that_never_reached_the_inverter_is_listed_as_not_sent():
    history = await _history([
        {"params": {"updated_by": "me", "settings": {"a": 5}}, "status": "timeout", "error": "expired"}])
    change = history.saves[0].changes[0]
    assert (change.key, change.requested, change.status) == ("a", 5, "not_written")


@pytest.mark.asyncio
async def test_people_outside_the_organization_are_refused():
    with pytest.raises(HTTPException) as exc:
        await _history([], member=False)
    assert exc.value.status_code == 403
