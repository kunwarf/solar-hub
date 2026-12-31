"""Stored goals of inverters."""
from typing import Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ..models.inverter_goal_model import InverterGoalModel


class SQLAlchemyInverterGoalRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def get(self, device_id: UUID) -> Optional[InverterGoalModel]:
        return await self._session.get(InverterGoalModel, device_id)

    def add(self, goal: InverterGoalModel) -> None:
        self._session.add(goal)
