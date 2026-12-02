from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import now_utc
from app.database.models.base import Base, TimestampMixin


class EmailAccount(Base, TimestampMixin):
    __tablename__ = "email_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(
        String(32), default="microsoft_graph", nullable=False
    )
    email_address: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    reply_to: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    signature: Mapped[str] = mapped_column(Text, default="", nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    oauth_status: Mapped[str] = mapped_column(
        String(32), default="not_connected", nullable=False
    )
    token_cache_path: Mapped[str] = mapped_column(String(1024), default="", nullable=False)
    last_authorized_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)


class EmailRecipient(Base, TimestampMixin):
    __tablename__ = "email_recipients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    display_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    email_address: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class EmailSubscription(Base, TimestampMixin):
    __tablename__ = "email_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    body_config_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, nullable=False
    )
    subject_template: Mapped[str] = mapped_column(
        String(512),
        default="【QQ群总结】{total_messages}条消息｜{active_group_count}个有消息的群｜{period_start}-{period_end}",
        nullable=False,
    )


class EmailSubscriptionAddress(Base):
    __tablename__ = "email_subscription_addresses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("email_subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    address_type: Mapped[str] = mapped_column(String(8), nullable=False)
    email_address: Mapped[str] = mapped_column(String(255), nullable=False)
    recipient_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("email_recipients.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )


class EmailSubscriptionGroup(Base):
    __tablename__ = "email_subscription_groups"
    __table_args__ = (
        UniqueConstraint("subscription_id", "group_id", name="uq_subscription_group"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("email_subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    group_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("groups.group_id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, nullable=False
    )
