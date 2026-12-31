"""Highest 30-minute demand of each bill."""
from datetime import date, datetime
from typing import List, Optional
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ....domain.entities.device import DeviceType
from ..models.device_model import DeviceModel
from ..models.site_demand_model import SiteDemandModel


class SQLAlchemySiteDemandRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def sites_with_inverters(self) -> List[UUID]:
        return list(await self._session.scalars(
            select(DeviceModel.site_id).where(DeviceModel.device_type == DeviceType.INVERTER).distinct()))

    async def latest(self, site_id: UUID, limit: int = 1) -> List[SiteDemandModel]:
        """The newest bills first."""
        rows = await self._session.scalars(
            select(SiteDemandModel).where(SiteDemandModel.site_id == site_id)
            .order_by(SiteDemandModel.cycle_start.desc()).limit(limit)
            .execution_options(populate_existing=True))
        return list(rows)

    async def record(
        self, site_id: UUID, cycle_start: date, until: datetime,
        kw: Optional[float], at: Optional[datetime], since: Optional[datetime],
    ) -> None:
        """Add a measurement.  The highest value stays, also when two processes write at once."""
        new = insert(SiteDemandModel).values(
            site_id=site_id, cycle_start=cycle_start, measured_kw=kw, measured_at=at,
            measured_from=since, measured_until=until)
        old, higher = SiteDemandModel, new.excluded.measured_kw > func.coalesce(SiteDemandModel.measured_kw, -1)
        await self._session.execute(new.on_conflict_do_update(
            index_elements=["site_id", "cycle_start"],
            set_={
                "measured_kw": func.greatest(old.measured_kw, new.excluded.measured_kw),
                "measured_at": case((higher, new.excluded.measured_at), else_=old.measured_at),
                "measured_from": func.least(old.measured_from, new.excluded.measured_from),
                "measured_until": func.greatest(old.measured_until, new.excluded.measured_until),
            }))

    async def correct(
        self, site_id: UUID, cycle_start: date, kw: Optional[float], user_id: UUID, now: datetime,
    ) -> None:
        """Store what the bill says; None returns to the measured value."""
        values = {"corrected_kw": kw, "corrected_by": user_id, "corrected_at": now}
        await self._session.execute(
            insert(SiteDemandModel).values(site_id=site_id, cycle_start=cycle_start, **values)
            .on_conflict_do_update(index_elements=["site_id", "cycle_start"], set_=values))
