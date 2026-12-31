"""
The highest 30-minute import (MDI) of a site, one row per bill, kept for good.
"""
from datetime import date, datetime
from typing import Optional
from uuid import UUID

from sqlalchemy import Date, DateTime, Float, ForeignKey
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class SiteDemandModel(Base):
    __tablename__ = "site_demands"

    site_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True)
    # First day of the billing month
    cycle_start: Mapped[date] = mapped_column(Date, primary_key=True)
    measured_kw: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # End of the 30 minutes with that demand
    measured_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The readings that were looked at
    measured_from: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    measured_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the bill says, entered by a person; the measured value is kept
    corrected_kw: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    corrected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    corrected_by: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    @property
    def kw(self) -> Optional[float]:
        """The value that counts."""
        return self.measured_kw if self.corrected_kw is None else self.corrected_kw
