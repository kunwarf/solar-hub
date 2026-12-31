"""
The goal an inverter works towards.  One row per inverter; without a goal until
the first plan is approved.
"""
from datetime import datetime
from typing import Any, Dict, Optional
from uuid import UUID

from sqlalchemy import Boolean, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class InverterGoalModel(Base):
    __tablename__ = "inverter_goals"

    device_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    goal: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    save_for_peak: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # First day of the suggestion period
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_by: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # What each setting was before the first goal changed it
    baseline: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # When a group of settings was returned to automatic
    released: Mapped[Dict[str, str]] = mapped_column(JSONB, nullable=False)
