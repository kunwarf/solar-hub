"""add site_demands table

Revision ID: 20261231_demand01
Revises: 20261231_goal01
Create Date: 2026-12-31 18:00:00.000000+00:00

Only adds a table; nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "20261231_demand01"
down_revision: Union[str, None] = "20261231_goal01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "site_demands",
        sa.Column("site_id", UUID(as_uuid=True), sa.ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("cycle_start", sa.Date(), primary_key=True),
        sa.Column("measured_kw", sa.Float(), nullable=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("measured_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("measured_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("corrected_kw", sa.Float(), nullable=True),
        sa.Column("corrected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("corrected_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("site_demands")
