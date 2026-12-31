"""add inverter_goals table

Revision ID: 20261231_goal01
Revises: 20260408_mqtt01
Create Date: 2026-12-31 12:00:00.000000+00:00

Only adds a table; nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "20261231_goal01"
down_revision: Union[str, None] = "20260408_mqtt01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "inverter_goals",
        sa.Column("device_id", UUID(as_uuid=True), sa.ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("goal", sa.String(20), nullable=True),
        sa.Column("save_for_peak", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("baseline", JSONB(), nullable=False, server_default="{}"),
        sa.Column("released", JSONB(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_table("inverter_goals")
