"""
Goals: the owner picks what the inverter should work towards, sees the plan,
and approves it.  Nothing is sent without that approval.
"""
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
from ...application.services.goal_service import SUGGESTION_DAYS, GoalError, peak_hours
from ...config import get_settings
from ...domain.entities.device import DeviceType
from ...domain.entities.user import User
from ...infrastructure.cache.telemetry_cache import TelemetryCacheReader
from ...infrastructure.database.models.inverter_goal_model import InverterGoalModel
from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError

router = APIRouter(prefix="/devices", tags=["Goals"])

Goal = Literal["self", "sell", "care"]
Today = Literal["full", "nogrid", "away", "pause", "safe"]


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


class PreviewRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False
    settings: Dict[str, Any] = Field(..., description="What the inverter holds now")
    today: Optional[Today] = None


class ChooseRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False


class ApproveRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False
    changes: Dict[str, Any] = Field(..., min_length=1, description="The changes the person was shown")
    previous: Dict[str, Any] = Field(default_factory=dict, description="The values before them")
    reason: Optional[str] = Field(None, max_length=300)
    today: Optional[Today] = Field(None, description="Ends by itself at 06:00")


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


def _can_send(family: str, device) -> bool:
    return get_settings().may_send_goal(family, device.serial_number)


def _day(stored: Optional[InverterGoalModel]) -> Optional[int]:
    return (datetime.now(timezone.utc) - stored.started_at).days + 1 if stored and stored.started_at else None


def _can_automate(stored: Optional[InverterGoalModel], family: str, device) -> bool:
    """After the days of suggestions, and only where sending was tested."""
    return bool(stored and stored.goal and _day(stored) > SUGGESTION_DAYS and _can_send(family, device))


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
    stored = await uow.inverter_goals.get(device_id)
    peak = peak_hours(await site_demand_service.billing_settings(uow, await uow.sites.get_by_id(device.site_id)))
    return GoalResponse(
        goal=stored.goal if stored else None,
        save_for_peak=stored.save_for_peak if stored else False,
        day=_day(stored), goals=gs.goals_of(family), can_send=_can_send(family, device), peak_hours=peak,
        setting_keys=gs.keys_to_read(family), automatic=bool(stored and stored.automatic),
        can_automate=_can_automate(stored, family, device),
        today=stored.today_now(datetime.now(timezone.utc)) if stored else None,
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
    try:
        plan = await days.make_preview(
            uow, system_b_client, cache, device, site, family, request.goal, request.save_for_peak, request.settings,
            request.today)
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
    _, family = await _inverter(device_id, current_user, uow, require_manage=True)
    _check_goal(request.goal, family)
    _choose(await _stored_goal(device_id, current_user, uow), request.goal, request.save_for_peak)
    await uow.commit()


@router.post(
    "/{device_id}/goal/approve", response_model=UpdateSettingsResponse,
    summary="Choose a goal and send the changes of its plan")
async def approve_goal(
    device_id: UUID,
    request: ApproveRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> UpdateSettingsResponse:
    device, family = await _inverter(device_id, current_user, uow, require_manage=True)
    _check_goal(request.goal, family)
    if not _can_send(family, device):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Plans for this type of inverter are suggestions only, until they are tested on a real one")
    if not set(request.changes) <= gs.goal_keys(family):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A goal may not change these settings")

    sent = await send_settings(
        device, request.changes, current_user, system_b_client,
        source="goal", goal=GOALS[request.goal], reason=request.reason)

    stored = await _stored_goal(device_id, current_user, uow)
    _choose(stored, request.goal, request.save_for_peak)
    before = {k: v for k, v in request.previous.items() if k in request.changes}
    stored.baseline = {**before, **stored.baseline}
    site = await uow.sites.get_by_id(device.site_id)
    if request.today:
        # The first values count, when one choice for today follows another
        restore = stored.today_restore or {}
        _set_today(stored, request.today, site)
        stored.today_restore = {**before, **restore}
    else:
        stored.today, stored.today_until, stored.today_restore = None, None, {}
    await _note(uow, device, site, "safe" if request.today == "safe" else "approved",
                (f"“{TODAY[request.today]}” was sent" if request.today else "The plan was approved and sent")
                + f" by {current_user.full_name}.")
    await uow.commit()
    return sent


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
    stored = await uow.inverter_goals.get(device_id)
    if request.today and not (stored and stored.goal and _can_send(family, device)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Nothing is sent to this inverter yet, so there is nothing to change")
    if request.today not in (None, stored and stored.today) and not stored.automatic:
        raise HTTPException(status.HTTP_409_CONFLICT, "Look at the plan for this first, then approve it")
    if stored is None or request.today == stored.today_now(datetime.now(timezone.utc)):
        return
    stored = await _stored_goal(device_id, current_user, uow)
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
    if request.automatic and not _can_automate(await uow.inverter_goals.get(device_id), family, device):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Automatic planning opens after {SUGGESTION_DAYS} days of suggestions, once this type of inverter was tested")
    stored = await _stored_goal(device_id, current_user, uow)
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
    await _inverter(device_id, current_user, uow)
    return [
        {"day": row.day.isoformat(), "goal": row.goal, "how": row.how, "events": row.events, "result": row.result,
         # Only the plan of today is shown in full
         "plan": {k: v for k, v in row.plan.items() if k not in ("setup", "level")},
         "latest": None if i else {k: v for k, v in row.latest.items() if k not in ("setup", "level")}}
        for i, row in enumerate(await uow.inverter_goals.days(device_id, limit))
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
        return await days.learned(uow, system_b_client, device, await uow.sites.get_by_id(device.site_id))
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
    _, family = await _inverter(device_id, current_user, uow, require_manage=True)
    if request.group not in gs.GROUPS[family]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown group of settings")
    stored = await _stored_goal(device_id, current_user, uow)
    stored.released = {**stored.released, request.group: stored.updated_at.isoformat()}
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
