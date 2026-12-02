"""add group message backfill cursor

Revision ID: b41c7d9e2a10
Revises: 8f3a1c9d2b47
Create Date: 2026-10-31
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "b41c7d9e2a10"
down_revision = "8f3a1c9d2b47"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("groups", schema=None) as batch_op:
        batch_op.add_column(sa.Column("backfill_cursor_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("groups", schema=None) as batch_op:
        batch_op.drop_column("backfill_cursor_at")
