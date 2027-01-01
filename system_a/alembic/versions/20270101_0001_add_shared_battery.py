"""inverters that share one battery

Revision ID: 20270101_battery01
Revises: 20261231_goal02
Create Date: 2027-01-01 12:00:00.000000+00:00

Only adds two empty columns; nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "20270101_battery01"
down_revision: Union[str, None] = "20261231_goal02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("inverter_goals", sa.Column(
        "shares_with", UUID(as_uuid=True), sa.ForeignKey("devices.id", ondelete="SET NULL"), nullable=True))
    op.add_column("inverter_goals", sa.Column("battery_kwh", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("inverter_goals", "battery_kwh")
    op.drop_column("inverter_goals", "shares_with")
