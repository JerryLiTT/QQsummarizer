from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.core.timezone import as_local, local_to_utc, now_utc
from app.database.database import Database
from app.database.models import (
    AuditEvent,
    EmailSendTask,
    Group,
    MediaFile,
    Message,
    QQSendTask,
    RecallEvent,
    Summary,
    SummaryTask,
)
from app.database.repositories import emails as email_repo
from app.services.config_service import ConfigService


def _count(session, model) -> int:  # type: ignore[no-untyped-def]
    return int(session.scalar(select(func.count()).select_from(model)) or 0)


def _status_counts(session, model) -> dict[str, int]:  # type: ignore[no-untyped-def]
    rows = session.execute(select(model.status, func.count()).group_by(model.status))
    return {str(status): int(count) for status, count in rows}


def _local_day_start(now: datetime) -> datetime:
    local_now = as_local(now)
    return local_to_utc(
        local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    )


def dashboard_snapshot(db: Database) -> dict[str, Any]:
    now = now_utc()
    day_start = _local_day_start(now)
    with db.session() as session:
        config = ConfigService(session)
        group_total = _count(session, Group)
        group_enabled = int(
            session.scalar(
                select(func.count())
                .select_from(Group)
                .where(Group.enabled.is_(True))
            )
            or 0
        )
        group_summary_enabled = int(
            session.scalar(
                select(func.count())
                .select_from(Group)
                .where(Group.enabled.is_(True), Group.summary_enabled.is_(True))
            )
            or 0
        )
        message_total = _count(session, Message)
        message_today = int(
            session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.message_time >= day_start, Message.message_time <= now)
            )
            or 0
        )
        message_last_hour = int(
            session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.message_time >= now - timedelta(hours=1), Message.message_time <= now)
            )
            or 0
        )
        recall_total = _count(session, RecallEvent)
        summary_total = _count(session, Summary)
        summary_today = int(
            session.scalar(
                select(func.count())
                .select_from(Summary)
                .where(Summary.created_at >= day_start)
            )
            or 0
        )
        media_rows = session.execute(
            select(MediaFile.download_status, func.count(), func.coalesce(func.sum(MediaFile.size_bytes), 0))
            .group_by(MediaFile.download_status)
        )
        media_by_status: dict[str, int] = {}
        media_bytes = 0
        for status, count, size in media_rows:
            media_by_status[str(status)] = int(count)
            media_bytes += int(size or 0)
        last_summary_at = session.scalar(select(func.max(Summary.created_at)))
        task_counts = _status_counts(session, SummaryTask)
        qq_counts = _status_counts(session, QQSendTask)
        email_counts = _status_counts(session, EmailSendTask)
        account = email_repo.get_account(session)
        account_info = (
            {
                "email_address": account.email_address,
                "oauth_status": account.oauth_status,
                "last_error": account.last_error,
                "last_authorized_at": account.last_authorized_at,
            }
            if account
            else None
        )
        recent_audit = list(
            session.scalars(
                select(AuditEvent)
                .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                .limit(8)
            )
        )
        audit_items = [
            {
                "id": item.id,
                "username": item.username,
                "action": item.action,
                "object_type": item.object_type,
                "object_id": item.object_id,
                "created_at": item.created_at,
            }
            for item in recent_audit
        ]
        last_retention = config.get_str("last_retention_run")
    return {
        "groups": {
            "total": group_total,
            "enabled": group_enabled,
            "summary_enabled": group_summary_enabled,
        },
        "messages": {
            "total": message_total,
            "today": message_today,
            "last_hour": message_last_hour,
        },
        "recalls": {"total": recall_total},
        "summaries": {
            "total": summary_total,
            "today": summary_today,
            "last_at": last_summary_at,
        },
        "media": {
            "count": sum(media_by_status.values()),
            "downloaded": media_by_status.get("downloaded", 0),
            "pending": media_by_status.get("pending", 0),
            "failed": media_by_status.get("failed", 0),
            "bytes": media_bytes,
        },
        "tasks": task_counts,
        "qq": qq_counts,
        "email": email_counts,
        "email_account": account_info,
        "recent_audit": audit_items,
        "last_retention_run": last_retention,
        "now_local": as_local(now),
    }
