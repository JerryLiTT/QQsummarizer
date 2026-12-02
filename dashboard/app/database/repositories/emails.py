from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.database.models import (
    EmailAccount,
    EmailRecipient,
    EmailSendTask,
    EmailSubscription,
    EmailSubscriptionAddress,
    EmailSubscriptionGroup,
)


def get_account(session: Session) -> EmailAccount | None:
    return session.scalar(select(EmailAccount).order_by(EmailAccount.id).limit(1))


def ensure_account(session: Session) -> EmailAccount:
    account = get_account(session)
    if account is None:
        from app.services.config_service import ConfigService

        timezone_name = ConfigService(session).get_str("default_timezone")
        account = EmailAccount(
            provider="microsoft_graph",
            timezone=timezone_name or "Asia/Shanghai",
        )
        session.add(account)
        session.flush()
    return account


def list_recipients(session: Session) -> list[EmailRecipient]:
    return list(
        session.scalars(
            select(EmailRecipient).order_by(EmailRecipient.email_address)
        )
    )


def get_recipient(session: Session, recipient_id: int) -> EmailRecipient | None:
    return session.get(EmailRecipient, recipient_id)


def list_subscriptions(session: Session, *, enabled_only: bool = False) -> list[EmailSubscription]:
    stmt = select(EmailSubscription).order_by(EmailSubscription.name, EmailSubscription.id)
    if enabled_only:
        stmt = stmt.where(EmailSubscription.enabled.is_(True))
    return list(session.scalars(stmt))


def get_subscription(session: Session, subscription_id: int) -> EmailSubscription | None:
    return session.get(EmailSubscription, subscription_id)


def subscription_addresses(
    session: Session, subscription_id: int
) -> list[EmailSubscriptionAddress]:
    return list(
        session.scalars(
            select(EmailSubscriptionAddress)
            .where(EmailSubscriptionAddress.subscription_id == subscription_id)
            .order_by(EmailSubscriptionAddress.id)
        )
    )


def subscription_groups(session: Session, subscription_id: int) -> list[str]:
    return list(
        session.scalars(
            select(EmailSubscriptionGroup.group_id)
            .where(EmailSubscriptionGroup.subscription_id == subscription_id)
            .order_by(EmailSubscriptionGroup.id)
        )
    )


def set_addresses(
    session: Session,
    subscription_id: int,
    addresses: list[dict[str, Any]],
) -> None:
    session.execute(
        delete(EmailSubscriptionAddress).where(
            EmailSubscriptionAddress.subscription_id == subscription_id
        )
    )
    for item in addresses:
        session.add(
            EmailSubscriptionAddress(
                subscription_id=subscription_id,
                address_type=item["address_type"],
                email_address=item["email_address"],
                recipient_id=item.get("recipient_id"),
            )
        )
    session.flush()


def set_groups(session: Session, subscription_id: int, group_ids: list[str]) -> None:
    session.execute(
        delete(EmailSubscriptionGroup).where(
            EmailSubscriptionGroup.subscription_id == subscription_id
        )
    )
    for group_id in dict.fromkeys(group_ids):
        session.add(
            EmailSubscriptionGroup(subscription_id=subscription_id, group_id=group_id)
        )
    session.flush()


def find_auto_task(
    session: Session, idempotency_key: str
) -> EmailSendTask | None:
    return session.scalar(
        select(EmailSendTask).where(EmailSendTask.idempotency_key == idempotency_key)
    )


def latest_auto_task(
    session: Session, subscription_id: int
) -> EmailSendTask | None:
    return session.scalar(
        select(EmailSendTask)
        .where(
            EmailSendTask.subscription_id == subscription_id,
            EmailSendTask.is_manual.is_(False),
        )
        .order_by(EmailSendTask.period_end.desc(), EmailSendTask.id.desc())
        .limit(1)
    )


def create_email_task(session: Session, **values: Any) -> tuple[EmailSendTask, bool]:
    key = values.get("idempotency_key")
    if key:
        existing = find_auto_task(session, key)
        if existing is not None:
            return existing, False
    task = EmailSendTask(**values)
    try:
        with session.begin_nested():
            session.add(task)
    except IntegrityError:
        if not key:
            raise
        existing = find_auto_task(session, key)
        if existing is None:
            raise
        return existing, False
    return task, True


def get_email_task(session: Session, task_id: int) -> EmailSendTask | None:
    return session.get(EmailSendTask, task_id)


def claim_next_email_task(session: Session) -> EmailSendTask | None:
    now = now_utc()
    task = session.scalar(
        select(EmailSendTask)
        .where(
            or_(
                EmailSendTask.status == "queued",
                (
                    (EmailSendTask.status == "retrying")
                    & (
                        (EmailSendTask.retry_after_at.is_(None))
                        | (EmailSendTask.retry_after_at <= now)
                    )
                ),
            )
        )
        .order_by(EmailSendTask.created_at, EmailSendTask.id)
        .limit(1)
    )
    if task is None:
        return None
    task.status = "sending"
    session.flush()
    return task


def list_email_tasks(
    session: Session,
    *,
    status: str | None = None,
    subscription_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[EmailSendTask], int]:
    conditions = []
    if status:
        conditions.append(EmailSendTask.status == status)
    if subscription_id:
        conditions.append(EmailSendTask.subscription_id == subscription_id)
    total = int(
        session.scalar(
            select(func.count()).select_from(EmailSendTask).where(*conditions)
        )
        or 0
    )
    rows = list(
        session.scalars(
            select(EmailSendTask)
            .where(*conditions)
            .order_by(EmailSendTask.created_at.desc(), EmailSendTask.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return rows, total


def count_email_tasks_by_status(session: Session) -> dict[str, int]:
    rows = session.execute(
        select(EmailSendTask.status, func.count()).group_by(EmailSendTask.status)
    )
    return {str(status): int(count) for status, count in rows}


def mark_email_accepted(session: Session, task: EmailSendTask) -> None:
    task.status = "graph_accepted"
    task.graph_accepted_at = now_utc()
    task.retry_after_at = None
    task.last_error = ""
    task.failure_kind = ""


def mark_email_retry(
    session: Session, task: EmailSendTask, error: str, *, retry_after_at: datetime
) -> None:
    task.status = "retrying"
    task.retry_count += 1
    task.last_error = error[:4000]
    task.failure_kind = "transient"
    task.retry_after_at = retry_after_at


def mark_email_failed(
    session: Session, task: EmailSendTask, error: str, *, kind: str = "permanent"
) -> None:
    task.status = "failed"
    task.last_error = error[:4000]
    task.failure_kind = kind
    task.retry_after_at = None


def pending_email_tasks(session: Session) -> list[EmailSendTask]:
    return list(
        session.scalars(
            select(EmailSendTask).where(
                EmailSendTask.status.in_(["queued", "retrying", "sending"])
            )
        )
    )
