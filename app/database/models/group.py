from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import now_utc
from app.database.models.base import Base, TimestampMixin


class Group(Base, TimestampMixin):
    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    group_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    summary_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    summary_period_minutes: Mapped[int] = mapped_column(
        Integer, default=60, nullable=False
    )
    daily_first_minutes: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    include_self_messages: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    qq_send_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allow_email: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_seen_message_at: Mapped[datetime | None] = mapped_column(DateTime)
    backfill_cursor_at: Mapped[datetime | None] = mapped_column(DateTime)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("group_id", "message_id", name="uq_messages_group_message"),
        Index("ix_messages_group_time", "group_id", "message_time"),
        Index("ix_messages_sender_time", "sender_id", "message_time"),
        Index("ix_messages_time", "message_time"),
        Index("ix_messages_recalled_time", "is_recalled", "message_time"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("groups.group_id"), nullable=False
    )
    message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sender_id: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    sender_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    message_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    message_type: Mapped[str] = mapped_column(String(32), default="group", nullable=False)
    text_content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    message_segments_json: Mapped[list[Any]] = mapped_column(
        JSON, default=list, nullable=False
    )
    reply_to_message_id: Mapped[str | None] = mapped_column(String(64))
    is_self_message: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_recalled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    raw_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )


class RecallEvent(Base):
    __tablename__ = "recall_events"
    __table_args__ = (
        UniqueConstraint(
            "group_id", "original_message_id", name="uq_recall_group_message"
        ),
        Index("ix_recalls_recall_time", "recall_time"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    original_message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sender_id: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    sender_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    original_time: Mapped[datetime | None] = mapped_column(DateTime)
    recall_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    original_message_content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    original_raw_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )


class MediaFile(Base):
    __tablename__ = "media_files"
    __table_args__ = (
        Index("ix_media_group_message", "group_id", "message_id"),
        Index("ix_media_status", "download_status"),
        Index("ix_media_time", "message_time"),
        Index("ix_media_type", "media_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    message_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    sender_id: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    sender_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    stored_filename: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    source_reference: Mapped[str] = mapped_column(Text, default="", nullable=False)
    local_path: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    download_status: Mapped[str] = mapped_column(
        String(16), default="pending", nullable=False
    )
    download_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    message_time: Mapped[datetime | None] = mapped_column(DateTime)
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )
