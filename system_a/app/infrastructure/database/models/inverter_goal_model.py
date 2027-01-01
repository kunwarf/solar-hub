"""
The goal an inverter works towards, and what was planned and happened each day.
"""
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String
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
    # The system sends the plans itself, allowed by this person
    automatic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    automatic_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    automatic_by: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # "Just for today", and the values to put back when it ends
    today: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    today_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    today_restore: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # After a failed read, the inverter is left alone until then
    retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Inverters on one battery are planned together. The first of them holds the goal and the days
    # of all; the others point to it, and only keep their own baseline, released and today_restore.
    shares_with: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True)
    battery_kwh: Mapped[Optional[float]] = mapped_column(Float, nullable=True)     # size of the shared battery

    def today_now(self, now: datetime) -> Optional[str]:
        return self.today if self.today and self.today_until and now < self.today_until else None


class GoalDayModel(Base):
    """One planning day (06:00 to 06:00) of one inverter."""
    __tablename__ = "goal_days"

    device_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    goal: Mapped[str] = mapped_column(String(20), nullable=False)
    # suggested, approved, automatic
    how: Mapped[str] = mapped_column(String(12), nullable=False, default="suggested")
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The first plan of the day, which the results are compared with, and the newest one
    plan: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False)
    latest: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # What the inverter held when it was last read: {values, read_only, at}
    settings: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False)
    events: Mapped[List[Dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    # How often each setting was written today by the system
    writes: Mapped[Dict[str, int]] = mapped_column(JSONB, nullable=False, default=dict)
    updates: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    off_plan_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    slowed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # None until the day is over and compared
    result: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB(none_as_null=True), nullable=True)
