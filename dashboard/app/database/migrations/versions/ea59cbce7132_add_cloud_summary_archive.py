"""Add cloud summary archive links and cached group rules.

Revision ID: ea59cbce7132
Revises: b41c7d9e2a10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "ea59cbce7132"
down_revision = "b41c7d9e2a10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("groups", sa.Column("cloud_rule_json", sa.JSON()))
    op.add_column("summary_tasks", sa.Column("cloud_job_id", sa.Integer()))
    op.add_column("summary_tasks", sa.Column("cloud_state", sa.String(24)))
    op.add_column("summary_tasks", sa.Column("cloud_next_at", sa.DateTime()))
    op.add_column("summary_tasks", sa.Column("cloud_message_count", sa.Integer()))
    op.create_index(
        "uq_summary_tasks_cloud_job", "summary_tasks", ["cloud_job_id"], unique=True
    )
    op.add_column("summaries", sa.Column("cloud_job_id", sa.Integer()))
    op.add_column("summaries", sa.Column("cloud_revision", sa.Integer()))
    op.add_column("summaries", sa.Column("cloud_rendered", sa.Text()))
    op.add_column(
        "summaries", sa.Column("cloud_archive_only", sa.Boolean(), server_default="0", nullable=False)
    )
    op.add_column(
        "summaries",
        sa.Column("cloud_delivery_pending", sa.Boolean(), server_default="0", nullable=False),
    )
    op.create_index(
        "uq_summaries_cloud_job_revision",
        "summaries",
        ["cloud_job_id", "cloud_revision"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_summaries_cloud_job_revision", table_name="summaries")
    op.drop_index("uq_summary_tasks_cloud_job", table_name="summary_tasks")
    op.drop_column("summaries", "cloud_delivery_pending")
    op.drop_column("summaries", "cloud_archive_only")
    op.drop_column("summaries", "cloud_rendered")
    op.drop_column("summaries", "cloud_revision")
    op.drop_column("summaries", "cloud_job_id")
    op.drop_column("summary_tasks", "cloud_message_count")
    op.drop_column("summary_tasks", "cloud_next_at")
    op.drop_column("summary_tasks", "cloud_state")
    op.drop_column("summary_tasks", "cloud_job_id")
    op.drop_column("groups", "cloud_rule_json")
