"""
Goals: the owner picks what the inverter should work towards, sees the plan,
and approves it.  Nothing is sent without that approval.
"""
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from ..dependencies import get_current_user, get_system_b_client_instance, get_telemetry_cache, get_unit_of_work
from .device_commands import UpdateSettingsResponse, check_device_access, send_settings
from ...application.interfaces.unit_of_work import UnitOfWork
from ...application.services import goal_settings as gs
from ...application.services.goal_planner import GOALS
from ...application.services import site_demand_service
from ...application.services.goal_service import SUGGESTION_DAYS, GoalError, peak_hours, preview
from ...application.services.outage_prediction_service import OutagePredictionService
from ...config import get_settings
from ...domain.entities.device import DeviceType
from ...domain.entities.user import User
from ...infrastructure.cache.telemetry_cache import TelemetryCacheReader
from ...infrastructure.database.connection import DatabaseManager
from ...infrastructure.database.models.inverter_goal_model import InverterGoalModel
from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError

router = APIRouter(prefix="/devices", tags=["Goals"])

Goal = Literal["self", "sell", "care"]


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


class PreviewRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False
    settings: Dict[str, Any] = Field(..., description="What the inverter holds now")


class ChooseRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False


class ApproveRequest(BaseModel):
    goal: Goal
    save_for_peak: bool = False
    changes: Dict[str, Any] = Field(..., min_length=1, description="The changes the person was shown")
    previous: Dict[str, Any] = Field(default_factory=dict, description="The values before them")
    reason: Optional[str] = Field(None, max_length=300)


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


def _can_send(family: str) -> bool:
    return family in get_settings().goal_families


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
        day=(datetime.now(timezone.utc) - stored.started_at).days + 1 if stored and stored.started_at else None,
        goals=gs.goals_of(family), can_send=_can_send(family), peak_hours=peak, setting_keys=gs.keys_to_read(family),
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
    devices = await uow.devices.get_by_site_id(device.site_id)
    try:
        writes = (await system_b_client.get_setting_changes(device_id, limit=1))["last_writes"]
        return await preview(
            device=device, site=site,
            site_inverters=sum(d.device_type == DeviceType.INVERTER for d in devices),
            family=family, goal=request.goal, save_for_peak=request.save_for_peak, values=request.settings,
            stored=await uow.inverter_goals.get(device_id),
            last_writes={w["key"]: w for w in writes},
            telemetry=await cache.get_telemetry(device.serial_number),
            prediction=await OutagePredictionService(DatabaseManager.get_session_factory()).predict(device.site_id),
            system_b=system_b_client,
            demand=await site_demand_service.current(uow, system_b_client, site),
            peak=peak_hours(await site_demand_service.billing_settings(uow, site)),
        )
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
    if not _can_send(family):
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
    stored.baseline = {**{k: v for k, v in request.previous.items() if k in request.changes}, **stored.baseline}
    await uow.commit()
    return sent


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
