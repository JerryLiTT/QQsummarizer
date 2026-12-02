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
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import now_utc
from app.database.models.base import Base


class QQSendTask(Base):
    __tablename__ = "qq_send_tasks"
    __table_args__ = (
        Index("ix_qq_tasks_status", "status"),
        Index("ix_qq_tasks_summary", "summary_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    summary_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("summaries.id", ondelete="CASCADE"), nullable=False
    )
    recipient_qq: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    message_payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    message_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    retry_after_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, onupdate=now_utc, nullable=False
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class EmailSendTask(Base):
    __tablename__ = "email_send_tasks"
    __table_args__ = (
        Index("ix_email_tasks_status", "status"),
        Index("ix_email_tasks_subscription_period", "subscription_id", "period_start"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("email_subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    period_start: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    subject: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    body_html: Mapped[str] = mapped_column(Text, default="", nullable=False)
    body_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    total_messages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    active_group_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="queued", nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    failure_kind: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    retry_after_at: Mapped[datetime | None] = mapped_column(DateTime)
    graph_accepted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, onupdate=now_utc, nullable=False
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(191), unique=True)
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
