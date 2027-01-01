"""
Goals: the owner picks what the inverter should work towards, sees the plan,
and approves it.  Nothing is sent without that approval.
"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from ..dependencies import get_current_user, get_system_b_client_instance, get_telemetry_cache, get_unit_of_work
from .device_commands import UpdateSettingsResponse, check_device_access, send_settings
from ...application.interfaces.unit_of_work import UnitOfWork
from ...application.services import goal_settings as gs
from ...application.services import goal_day_service as days
from ...application.services.goal_planner import GOALS, TODAY
from ...application.services import site_demand_service
from ...application.services.settings_commands import read_settings
from ...application.services.goal_service import SUGGESTION_DAYS, GoalError, name_of, peak_hours
from ...config import get_settings
from ...domain.entities.device import DeviceType
from ...domain.entities.user import User
from ...infrastructure.cache.telemetry_cache import TelemetryCacheReader
from ...infrastructure.database.models.inverter_goal_model import InverterGoalModel
from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError

router = APIRouter(prefix="/devices", tags=["Goals"])

# Below the 60 seconds after which a web server usually gives up on a request
ANSWER_SECONDS = 45

Goal = Literal["self", "sell", "care"]
Today = Literal["full", "nogrid", "away", "pause", "safe"]


class InverterName(BaseModel):
    id: UUID
    name: str
    serial_number: str


class SharedBattery(BaseModel):
    """Inverters on one battery have one goal and one plan"""

    inverters: List[InverterName]
    battery_kwh: Optional[float] = None


class GoalResponse(BaseModel):
    """The goal of an inverter, and what can be chosen"""

    goal: Optional[Goal] = None
    save_for_peak: bool = False
    day: Optional[int] = Field(None, description="Day of the suggestion period, from 1")
    suggestion_days: int = SUGGESTION_DAYS
    goals: List[Goal]
    can_send: bool = Field(..., description="Plans for this inverter type were tested on a real unit")
    peak_hours: Optional[List[int]] = Field(None, description="First and last hour of the evening peak price, if any")
    setting_keys: List[str] = Field(..., description="Settings to read before a preview")
    automatic: bool = Field(False, description="The system sends the plans itself")
    can_automate: bool = Field(False, description="A person may switch that on now")
    today: Optional[Today] = Field(None, description="What a person asked for just for today")
    shared: Optional[SharedBattery] = Field(None, description="Set when this inverter shares its battery")
    could_share: List[InverterName] = Field(
        default_factory=list, description="Other inverters of the site that may be on the same battery")


class PreviewRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False
    settings: Dict[str, Any] = Field(default_factory=dict, description="What the inverter holds now")
    inverters: Dict[UUID, Dict[str, Any]] = Field(
        default_factory=dict, description="The same for every inverter on a shared battery, in place of settings")
    today: Optional[Today] = None


class ChooseRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False


class InverterChanges(BaseModel):
    changes: Dict[str, Any] = Field(default_factory=dict, description="The changes the person was shown")
    previous: Dict[str, Any] = Field(default_factory=dict, description="The values before them")


class ApproveRequest(InverterChanges):
    goal: Goal
    save_for_peak: bool = False
    inverters: Dict[UUID, InverterChanges] = Field(
        default_factory=dict, description="The changes of every inverter on a shared battery, in place of changes")
    reason: Optional[str] = Field(None, max_length=300)
    today: Optional[Today] = Field(None, description="Ends by itself at 06:00")


class SentPart(BaseModel):
    device_id: UUID
    command_id: str


class ApproveResponse(UpdateSettingsResponse):
    inverters: List[SentPart] = Field(default_factory=list, description="One save for each inverter that changes")


class SharedBatteryRequest(BaseModel):
    inverters: List[UUID] = Field(..., max_length=20, description="The others on this battery; empty for none")
    battery_kwh: Optional[float] = Field(None, ge=0.5, le=10_000, description="Size of the shared battery")


class TodayRequest(BaseModel):
    today: Optional[Today] = Field(None, description="null goes back to the plan of the goal")


class AutomaticRequest(BaseModel):
    automatic: bool


class DemandRequest(BaseModel):
    kw: Optional[float] = Field(None, ge=0.1, le=10_000, description="From the bill; null returns to the measured value")
    cycle_start: Optional[date] = Field(None, description="First day of the bill; this month's bill if left out")


class ReleaseRequest(BaseModel):
    group: str


async def _inverter(device_id: UUID, user: User, uow: UnitOfWork, require_manage: bool = False):
    await check_device_access(device_id, user, uow, require_manage=require_manage)
    device = await uow.devices.get_by_id(device_id)
    family = gs.family_of(device.manufacturer)
    if device.device_type != DeviceType.INVERTER or family is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Goals are not available for this device")
    return device, family


async def _group(device, uow: UnitOfWork) -> List[Any]:
    """All inverters on the battery of this one. The first holds the goal and the days of all."""
    stored = await uow.inverter_goals.get(device.id)
    if stored and stored.shares_with:
        device = await uow.devices.get_by_id(stored.shares_with)
    others = await uow.inverter_goals.others(device.id)
    return [device, *[await uow.devices.get_by_id(o.device_id) for o in others]]


def _can_send(family: str, inverters: List[Any]) -> bool:
    return all(get_settings().may_send_goal(family, d.serial_number) for d in inverters)


def _names(devices) -> List[InverterName]:
    return [InverterName(id=d.id, name=name_of(d), serial_number=d.serial_number) for d in devices]


def _by_inverter(group: List[Any], own, of_all: Dict[UUID, Any]) -> Dict[UUID, Any]:
    """What a request holds for each inverter of the group."""
    if len(group) == 1:
        return {group[0].id: own}
    if set(of_all) != {d.id for d in group}:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The inverters on this battery have changed. Load the page again.")
    return of_all


def _day(stored: Optional[InverterGoalModel]) -> Optional[int]:
    return (datetime.now(timezone.utc) - stored.started_at).days + 1 if stored and stored.started_at else None


def _can_automate(stored: Optional[InverterGoalModel], family: str, inverters: List[Any]) -> bool:
    """After the days of suggestions, and only where sending was tested."""
    return bool(stored and stored.goal and _day(stored) > SUGGESTION_DAYS and _can_send(family, inverters))


def _check_goal(goal: str, family: str) -> None:
    if goal not in gs.goals_of(family):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This inverter does not support that goal")


async def _stored_goal(device_id: UUID, user: User, uow: UnitOfWork) -> InverterGoalModel:
    """The stored goal, about to be changed by this person."""
    stored = await uow.inverter_goals.get(device_id)
    if stored is None:
        stored = InverterGoalModel(device_id=device_id, save_for_peak=False, baseline={}, released={})
        uow.inverter_goals.add(stored)
    stored.updated_at, stored.updated_by = datetime.now(timezone.utc), user.id
    return stored


@router.get("/{device_id}/goal", response_model=GoalResponse, summary="Get the goal of an inverter")
async def get_goal(
    device_id: UUID,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> GoalResponse:
    device, family = await _inverter(device_id, current_user, uow)
    group = await _group(device, uow)
    stored = await uow.inverter_goals.get(group[0].id)
    could_share = []
    for d in await uow.devices.get_by_site_id(device.site_id):
        if d.device_type == DeviceType.INVERTER and gs.family_of(d.manufacturer) == family and d.id != device.id:
            theirs = await _group(d, uow)
            if len(theirs) == 1 or theirs[0].id == group[0].id:
                could_share.append(d)
    peak = peak_hours(await site_demand_service.billing_settings(uow, await uow.sites.get_by_id(device.site_id)))
    return GoalResponse(
        goal=stored.goal if stored else None,
        save_for_peak=stored.save_for_peak if stored else False,
        day=_day(stored), goals=gs.goals_of(family), can_send=_can_send(family, group), peak_hours=peak,
        setting_keys=gs.keys_to_read(family), automatic=bool(stored and stored.automatic),
        can_automate=_can_automate(stored, family, group),
        today=stored.today_now(datetime.now(timezone.utc)) if stored else None,
        shared=SharedBattery(inverters=_names(group), battery_kwh=stored.battery_kwh) if len(group) > 1 else None,
        could_share=_names(could_share),
    )


@router.post("/{device_id}/goal/preview", summary="Plan the rest of today for a goal; sends nothing")
async def preview_goal(
    device_id: UUID,
    request: PreviewRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
    cache: TelemetryCacheReader = Depends(get_telemetry_cache),
) -> Dict[str, Any]:
    device, family = await _inverter(device_id, current_user, uow)
    _check_goal(request.goal, family)
    site = await uow.sites.get_by_id(device.site_id)
    group = await _group(device, uow)
    held = _by_inverter(group, request.settings, request.inverters)
    try:
        plan = await days.make_preview(
            uow, system_b_client, cache, group[0], site, family, request.goal, request.save_for_peak,
            held[group[0].id], request.today, others={d.id: held[d.id] for d in group[1:]})
        plan.pop("expected")
        return plan
    except GoalError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    except SystemBClientError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The plan could not be made. Try again.")


def _choose(stored: InverterGoalModel, goal: str, save_for_peak: bool) -> None:
    """The days of suggestions count from the first choice."""
    stored.goal, stored.save_for_peak = goal, save_for_peak
    stored.started_at = stored.started_at or stored.updated_at


@router.put(
    "/{device_id}/goal", status_code=status.HTTP_204_NO_CONTENT,
    summary="Choose a goal without sending anything")
async def choose_goal(
    device_id: UUID,
    request: ChooseRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> None:
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    _check_goal(request.goal, family)
    lead = (await _group(device, uow))[0]
    _choose(await _stored_goal(lead.id, current_user, uow), request.goal, request.save_for_peak)
    await uow.commit()


@router.post(
    "/{device_id}/goal/approve", response_model=ApproveResponse,
    summary="Choose a goal and send the changes of its plan")
async def approve_goal(
    device_id: UUID,
    request: ApproveRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
    cache: TelemetryCacheReader = Depends(get_telemetry_cache),
) -> ApproveResponse:
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    _check_goal(request.goal, family)
    group = await _group(device, uow)
    if not _can_send(family, group):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Plans for this type of inverter are suggestions only, until they are tested on a real one")
    wanted = _by_inverter(group, request, request.inverters)
    if not any(w.changes for w in wanted.values()):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "There is nothing to send")
    if not {k for w in wanted.values() for k in w.changes} <= gs.goal_keys(family):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A goal may not change these settings")
    if len(group) > 1:
        # A plan for one battery needs all of its inverters.  One can drop out after
        # the plan was shown, so each has to answer now, before the first gets anything.
        for d in group:
            if not days.is_fresh(await cache.get_telemetry(d.serial_number), datetime.now(timezone.utc)):
                raise HTTPException(
                    status.HTTP_409_CONFLICT, f"{name_of(d)} has not reported for more than 10 minutes, so nothing was "
                    "sent. The plan needs all inverters on this battery.")
        await uow.commit()                          # no transaction is kept open while waiting

        async def answers(d) -> bool:
            keys = sorted(wanted[d.id].changes) or gs.keys_to_read(family)[:1]
            try:
                return bool(await asyncio.wait_for(read_settings(system_b_client, d, keys), ANSWER_SECONDS))
            except asyncio.TimeoutError:
                return False

        silent = [name_of(d) for d, ok in zip(group, await asyncio.gather(*map(answers, group))) if not ok]
        if silent:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"{' and '.join(silent)} did not answer, so nothing was sent. "
                "The plan needs all inverters on this battery.")

    sent, parts = None, []
    for d in group:
        if wanted[d.id].changes:
            sent = await send_settings(
                d, wanted[d.id].changes, current_user, system_b_client,
                source="goal", goal=GOALS[request.goal], reason=request.reason)
            parts.append(SentPart(device_id=d.id, command_id=sent.command_id))

    stored = await _stored_goal(group[0].id, current_user, uow)
    _choose(stored, request.goal, request.save_for_peak)
    site = await uow.sites.get_by_id(device.site_id)
    if request.today:
        _set_today(stored, request.today, site)
    else:
        stored.today = stored.today_until = None
    for d in group:
        row = stored if d is group[0] else await uow.inverter_goals.get(d.id)
        before = {k: v for k, v in wanted[d.id].previous.items() if k in wanted[d.id].changes}
        row.baseline = {**before, **row.baseline}
        # The first values count, when one choice for today follows another
        row.today_restore = {**before, **(row.today_restore or {})} if request.today else {}
    await _note(uow, group[0], site, "safe" if request.today == "safe" else "approved",
                (f"“{TODAY[request.today]}” was sent" if request.today else "The plan was approved and sent")
                + f" by {current_user.full_name}.")
    await uow.commit()
    return ApproveResponse(**sent.model_dump(), inverters=parts)


def _set_today(stored: InverterGoalModel, today: str, site) -> None:
    local = datetime.now(days.zone_of(site))
    stored.today = today
    stored.today_until = days.day_start(days.day_of(local) + timedelta(days=1), local.tzinfo)


async def _note(uow: UnitOfWork, device, site, how: Optional[str], text: str) -> None:
    """Write what a person did into the results of the day."""
    now = datetime.now(days.zone_of(site))
    row = await uow.inverter_goals.day(device.id, days.day_of(now))
    if row:
        row.how = how or row.how
        await uow.inverter_goals.log(device.id, row.day, now, text, "person")


@router.put(
    "/{device_id}/goal/today", status_code=status.HTTP_204_NO_CONTENT,
    summary="Set or end what counts just for today")
async def set_today(
    device_id: UUID,
    request: TodayRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> None:
    """The next check, within 2 minutes, makes the new plan or puts the settings back."""
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    group = await _group(device, uow)
    device = group[0]
    stored = await uow.inverter_goals.get(device.id)
    if request.today and not (stored and stored.goal and _can_send(family, group)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Nothing is sent to this inverter yet, so there is nothing to change")
    if request.today not in (None, stored and stored.today) and not stored.automatic:
        raise HTTPException(status.HTTP_409_CONFLICT, "Look at the plan for this first, then approve it")
    if stored is None or request.today == stored.today_now(datetime.now(timezone.utc)):
        return
    stored = await _stored_goal(device.id, current_user, uow)
    site = await uow.sites.get_by_id(device.site_id)
    if request.today:
        _set_today(stored, request.today, site)
        text = f"“{TODAY[request.today]}” was chosen by {current_user.full_name}, until 06:00."
    else:
        text = f"Back to the plan of the goal, chosen by {current_user.full_name}."
        stored.today = stored.today_until = None
    await _note(uow, device, site, None, text)
    await uow.commit()


@router.put(
    "/{device_id}/goal/automatic", status_code=status.HTTP_204_NO_CONTENT,
    summary="Let the system send the plans itself, or go back to suggestions")
async def set_automatic(
    device_id: UUID,
    request: AutomaticRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> None:
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    group = await _group(device, uow)
    device = group[0]
    if request.automatic and not _can_automate(await uow.inverter_goals.get(device.id), family, group):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Automatic planning opens after {SUGGESTION_DAYS} days of suggestions, once this type of inverter was tested")
    stored = await _stored_goal(device.id, current_user, uow)
    if bool(stored.automatic) == request.automatic:
        return
    stored.automatic = request.automatic
    if request.automatic:
        stored.automatic_at, stored.automatic_by = stored.updated_at, current_user.id
    elif stored.today == "pause":
        stored.today = stored.today_until = None
    await _note(uow, device, await uow.sites.get_by_id(device.site_id), None,
                f"Automatic planning was switched {'on' if request.automatic else 'off'} by {current_user.full_name}.")
    await uow.commit()


@router.get("/{device_id}/goal/days", summary="The plans of the past days and what really happened, newest first")
async def goal_days(
    device_id: UUID,
    limit: int = Query(30, ge=1, le=90),
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> List[Dict[str, Any]]:
    device, _ = await _inverter(device_id, current_user, uow)
    group = await _group(device, uow)
    ids = [str(d.id) for d in group]
    rows = [row for row in await uow.inverter_goals.days(group[0].id, limit)
            # Days from before the battery was shared do not compare
            if (row.plan.get("inverters") or [str(row.device_id)]) == ids]
    return [
        {"day": row.day.isoformat(), "goal": row.goal, "how": row.how, "events": row.events, "result": row.result,
         # Only the plan of today is shown in full
         "plan": {k: v for k, v in row.plan.items() if k not in ("setup", "level")},
         "latest": None if i else {k: v for k, v in row.latest.items() if k not in ("setup", "level")}}
        for i, row in enumerate(rows)
    ]


@router.get("/{device_id}/goal/learned", summary="What was learned about this home")
async def goal_learned(
    device_id: UUID,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> Dict[str, Any]:
    device, _ = await _inverter(device_id, current_user, uow)
    try:
        return await days.learned(uow, system_b_client, (await _group(device, uow))[0], await uow.sites.get_by_id(device.site_id))
    except SystemBClientError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The history of this home could not be read. Try again.")


@router.post(
    "/{device_id}/goal/release", status_code=status.HTTP_204_NO_CONTENT,
    summary="Return settings a person fixed to the goal")
async def release_settings(
    device_id: UUID,
    request: ReleaseRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> None:
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    if request.group not in gs.GROUPS[family]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown group of settings")
    for d in await _group(device, uow):
        stored = await _stored_goal(d.id, current_user, uow)
        stored.released = {**stored.released, request.group: stored.updated_at.isoformat()}
    await uow.commit()


@router.put(
    "/{device_id}/shared-battery", status_code=status.HTTP_204_NO_CONTENT,
    summary="Say which inverters are on the same battery")
async def set_shared_battery(
    device_id: UUID,
    request: SharedBatteryRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> None:
    """They get one goal and one plan. Sends nothing; the goal is chosen again, and its days start again."""
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    before = await _group(device, uow)
    wanted = {device.id: device}
    for other_id in request.inverters:
        other = await uow.devices.get_by_id(other_id)
        if (other is None or other.site_id != device.site_id or other.device_type != DeviceType.INVERTER
                or gs.family_of(other.manufacturer) != family):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Only inverters of the same type at the same site can share a battery")
        theirs = await _group(other, uow)
        if len(theirs) > 1 and theirs[0].id != before[0].id:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{name_of(other)} already shares another battery")
        wanted[other.id] = other
    if len(wanted) > 1 and not request.battery_kwh:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The size of the shared battery is needed")

    size = request.battery_kwh if len(wanted) > 1 else None
    known = await uow.inverter_goals.get(before[0].id)
    if set(wanted) == {d.id for d in before} and size == (known.battery_kwh if known else None):
        return

    now = datetime.now(timezone.utc)
    rows = {i: await _stored_goal(i, current_user, uow) for i in dict.fromkeys([*(d.id for d in before), *wanted])}
    if set(wanted) != {d.id for d in before}:
        if any(row.today_now(now) or row.today_restore for row in rows.values()):
            raise HTTPException(
                status.HTTP_409_CONFLICT, "End “Just for today” first, and wait 2 minutes until the inverter has its "
                "earlier settings back")
        lead = before[0].id if before[0].id in wanted else device.id
        for i, row in rows.items():
            row.goal, row.started_at, row.automatic, row.battery_kwh = None, None, False, None
            row.shares_with = lead if i in wanted and i != lead else None
    else:
        lead = before[0].id
    rows[lead].battery_kwh = size
    names = ", ".join(name_of(d) for d in wanted.values())
    await _note(uow, wanted.get(lead, device), await uow.sites.get_by_id(device.site_id), None,
                (f"{names} share a battery of {request.battery_kwh:g} kWh" if len(wanted) > 1 else f"{names} has its own battery")
                + f", set by {current_user.full_name}.")
    await uow.commit()


@router.put(
    "/{device_id}/highest-demand", status_code=status.HTTP_204_NO_CONTENT,
    summary="Correct the highest demand of the site from a bill")
async def correct_highest_demand(
    device_id: UUID,
    request: DemandRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> None:
    device, _ = await _inverter(device_id, current_user, uow, require_manage=True)
    site = await uow.sites.get_by_id(device.site_id)
    try:
        await site_demand_service.correct(uow, site, request.cycle_start, request.kw, current_user.id)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
