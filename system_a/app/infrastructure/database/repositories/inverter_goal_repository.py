"""Stored goals of inverters, and their days."""
from datetime import date, datetime
from typing import List, Optional
from uuid import UUID

from sqlalchemy import String, cast, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ....domain.entities.device import DeviceStatus, DeviceType
from ..models.device_model import DeviceModel
from ..models.inverter_goal_model import GoalDayModel, InverterGoalModel


class SQLAlchemyInverterGoalRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def get(self, device_id: UUID) -> Optional[InverterGoalModel]:
        return await self._session.get(InverterGoalModel, device_id)

    def add(self, row: InverterGoalModel | GoalDayModel) -> None:
        self._session.add(row)

    async def others(self, device_id: UUID) -> List[InverterGoalModel]:
        """The inverters that are planned together with this one, because they share its battery."""
        site = select(DeviceModel.site_id).where(DeviceModel.id == device_id).scalar_subquery()
        return list(await self._session.scalars(
            select(InverterGoalModel).join(DeviceModel, DeviceModel.id == InverterGoalModel.device_id)
            .where(InverterGoalModel.shares_with == device_id, DeviceModel.site_id == site)
            .order_by(InverterGoalModel.device_id)))

    async def has_shared_battery(self, site_id: UUID) -> bool:
        return await self._session.scalar(
            select(InverterGoalModel.device_id).join(DeviceModel, DeviceModel.id == InverterGoalModel.device_id)
            .where(InverterGoalModel.shares_with.is_not(None), DeviceModel.site_id == site_id).limit(1)) is not None

    async def inverters(self) -> List[UUID]:
        """Every inverter in use."""
        return list(await self._session.scalars(
            select(DeviceModel.id).where(
                DeviceModel.device_type == DeviceType.INVERTER, DeviceModel.site_id.is_not(None),
                # As text: older databases do not know every status
                cast(DeviceModel.status, String).not_in(
                    [DeviceStatus.DECOMMISSIONED.value, DeviceStatus.MAINTENANCE.value]))
            .order_by(DeviceModel.id)))

    async def day(self, device_id: UUID, day: date) -> Optional[GoalDayModel]:
        return await self._session.get(GoalDayModel, (device_id, day))

    async def days(self, device_id: UUID, limit: int) -> List[GoalDayModel]:
        """The newest first."""
        return list(await self._session.scalars(
            select(GoalDayModel).where(GoalDayModel.device_id == device_id)
            .order_by(GoalDayModel.day.desc()).limit(limit)))

    async def unfinished(self, device_id: UUID, before: date) -> List[GoalDayModel]:
        """Days that are over and were not compared yet."""
        return list(await self._session.scalars(
            select(GoalDayModel).where(
                GoalDayModel.device_id == device_id, GoalDayModel.day < before, GoalDayModel.result.is_(None))
            .order_by(GoalDayModel.day)))

    async def log(self, device_id: UUID, day: date, at: datetime, text: str, kind: str = "info") -> None:
        """Add a line to the day, also when the app and the job write at once."""
        event = [{"at": at.isoformat(), "text": text, "kind": kind}]
        await self._session.execute(
            update(GoalDayModel).where(GoalDayModel.device_id == device_id, GoalDayModel.day == day)
            .values(events=GoalDayModel.events.op("||")(cast(event, JSONB)))
            .execution_options(synchronize_session=False))
