"""add goal_days table, automatic planning and "just for today"

Revision ID: 20261231_goal02
Revises: 20261231_demand01
Create Date: 2026-12-31 20:00:00.000000+00:00

Only adds a table and columns with defaults; nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "20261231_goal02"
down_revision: Union[str, None] = "20261231_demand01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = ("automatic", "automatic_at", "automatic_by", "today", "today_until", "today_restore", "retry_at")


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _json(name: str, default: str = "{}") -> sa.Column:
    return sa.Column(name, JSONB(), nullable=False, server_default=default)


def upgrade() -> None:
    for column in (
        sa.Column("automatic", sa.Boolean(), nullable=False, server_default="false"),
        _time("automatic_at"),
        sa.Column("automatic_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("today", sa.String(10), nullable=True), _time("today_until"), _json("today_restore"),
        _time("retry_at"),
    ):
        op.add_column("inverter_goals", column)
    op.create_table(
        "goal_days",
        sa.Column("device_id", UUID(as_uuid=True), sa.ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("goal", sa.String(20), nullable=False),
        sa.Column("how", sa.String(12), nullable=False, server_default="suggested"),
        sa.Column("planned_at", sa.DateTime(timezone=True), nullable=False),
        _json("plan"), _json("latest"), _json("settings"), _json("events", "[]"), _json("writes"),
        sa.Column("updates", sa.Integer(), nullable=False, server_default="0"),
        _time("off_plan_since"), _time("slowed_at"),
        sa.Column("result", JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("goal_days")
    for name in reversed(COLUMNS):
        op.drop_column("inverter_goals", name)
