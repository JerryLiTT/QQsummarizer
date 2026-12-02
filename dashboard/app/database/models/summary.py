from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import now_utc
from app.database.models.base import Base, TimestampMixin


class SummaryTask(Base, TimestampMixin):
    __tablename__ = "summary_tasks"
    __table_args__ = (
        Index(
            "uq_summary_tasks_auto_period",
            "group_id",
            "period_start",
            "period_end",
            unique=True,
            sqlite_where=text("is_auto = 1"),
        ),
        Index("ix_summary_tasks_status_priority", "status", "priority"),
        Index("ix_summary_tasks_group_period", "group_id", "period_start", "period_end"),
        Index("uq_summary_tasks_cloud_job", "cloud_job_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("groups.group_id"), nullable=False
    )
    period_start: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    ai_provider: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    is_auto: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    prompt_version_id: Mapped[int | None] = mapped_column(Integer)
    requested_by: Mapped[str] = mapped_column(String(64), default="scheduler", nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    cloud_job_id: Mapped[int | None] = mapped_column(Integer)
    cloud_state: Mapped[str | None] = mapped_column(String(24))
    cloud_next_at: Mapped[datetime | None] = mapped_column(DateTime)
    cloud_message_count: Mapped[int | None] = mapped_column(Integer)


class Summary(Base):
    __tablename__ = "summaries"
    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "period_start",
            "period_end",
            "version",
            name="uq_summary_group_period_version",
        ),
        Index("ix_summaries_group_period", "group_id", "period_start", "period_end"),
        Index("ix_summaries_group_created", "group_id", "created_at"),
        Index("ix_summaries_version", "version"),
        Index("uq_summaries_cloud_job_revision", "cloud_job_id", "cloud_revision", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("groups.group_id"), nullable=False
    )
    period_start: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    short_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    long_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    focus_points_json: Mapped[list[Any]] = mapped_column(JSON, default=list, nullable=False)
    source_message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    media_info_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, nullable=False
    )
    warnings_json: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    ai_provider: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    prompt_version_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("prompt_versions.id", ondelete="SET NULL")
    )
    summary_task_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("summary_tasks.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )
    created_by: Mapped[str] = mapped_column(String(64), default="system", nullable=False)
    cloud_job_id: Mapped[int | None] = mapped_column(Integer)
    cloud_revision: Mapped[int | None] = mapped_column(Integer)
    cloud_rendered: Mapped[str | None] = mapped_column(Text)
    cloud_archive_only: Mapped[bool] = mapped_column(
        Boolean, server_default=text("0"), nullable=False
    )
    cloud_delivery_pending: Mapped[bool] = mapped_column(
        Boolean, server_default=text("0"), nullable=False
    )


class SummaryChunk(Base):
    __tablename__ = "summary_chunks"
    __table_args__ = (
        UniqueConstraint("summary_task_id", "chunk_index", name="uq_chunk_task_index"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    summary_task_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("summary_tasks.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    message_start_id: Mapped[int | None] = mapped_column(Integer)
    message_end_id: Mapped[int | None] = mapped_column(Integer)
    message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    interim_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    ai_provider: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, onupdate=now_utc, nullable=False
    )
