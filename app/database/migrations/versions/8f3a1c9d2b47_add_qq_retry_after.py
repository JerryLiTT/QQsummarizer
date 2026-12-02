"""add qq send retry_after_at

Revision ID: 8f3a1c9d2b47
Revises: 2dfebbd7164e
Create Date: 2026-10-29
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "8f3a1c9d2b47"
down_revision = "2dfebbd7164e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("qq_send_tasks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("retry_after_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("qq_send_tasks", schema=None) as batch_op:
        batch_op.drop_column("retry_after_at")
