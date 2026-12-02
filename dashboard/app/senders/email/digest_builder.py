from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import local_zone, now_utc
from app.database.models import EmailAccount, EmailSubscription, Group, Summary
from app.database.repositories import emails as email_repo
from app.database.repositories import messages as message_repo
from app.database.repositories import summaries as summary_repo
from app.senders.email.subscription_service import (
    body_config,
    resolve_recipients,
    subscription_groups,
)
from app.services.config_service import ConfigService


@dataclass
class GroupDigest:
    group_id: str
    group_name: str
    state: str  # summary | empty | pending | failed | not_enabled
    message_count: int
    summaries: list[Summary] = field(default_factory=list)
    failure_notes: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.state == "summary" and bool(self.summaries)


@dataclass
class EmailDigest:
    subscription_id: int
    subscription_name: str
    period_start: datetime
    period_end: datetime
    groups: list[GroupDigest]
    total_messages: int
    active_group_count: int
    recipients: dict[str, list[str]]
    body_config: dict[str, Any]
    signature: str
    reply_to: str
    timezone: str
    subject_template: str
    ready: bool
    pending_groups: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def versions(self) -> list[tuple[str, int]]:
        return [
            (group.group_id, summary.version)
            for group in self.groups
            for summary in group.summaries
        ]

    @property
    def has_failed(self) -> bool:
        return any(group.state == "failed" for group in self.groups) or any(
            group.failure_notes for group in self.groups
        )


def _failure_reason(task_error: str, group_name: str) -> str:
    error = (task_error or "").strip()
    if error:
        return f"{group_name}：总结失败（{error[:200]}）"
    return f"{group_name}：总结失败"


def build_group_digest(
    session: Session,
    group: Group,
    period_start: datetime,
    period_end: datetime,
    *,
    include_cloud_archive: bool = False,
) -> GroupDigest:
    include_self = bool(group.include_self_messages)
    count = message_repo.count_period_messages(
        session,
        group.group_id,
        period_start,
        period_end,
        include_self=include_self,
    )
    summaries = summary_repo.summaries_within(
        session, group.group_id, period_start, period_end,
        include_cloud_archive=include_cloud_archive,
    )
    cloud_summaries = [summary for summary in summaries if summary.cloud_job_id is not None]
    count = max(count, sum(summary.source_message_count for summary in cloud_summaries))
    tasks = summary_repo.tasks_within(session, group.group_id, period_start, period_end)
    digest = GroupDigest(
        group_id=group.group_id,
        group_name=group.group_name or group.group_id,
        state="empty",
        message_count=count,
        summaries=summaries,
    )
    if count <= 0 and not cloud_summaries:
        return digest

    if summaries:
        digest.state = "summary"
        for task in tasks:
            if task.status == "failed":
                digest.failure_notes.append(
                    _failure_reason(task.error, digest.group_name)
                )
        return digest

    if not group.summary_enabled:
        digest.state = "not_enabled"
        digest.failure_notes.append(f"{digest.group_name}：本群未启用总结")
        return digest

    pending = [task for task in tasks if task.status in ("queued", "running", "retrying")]
    failed = [task for task in tasks if task.status == "failed"]
    if pending:
        digest.state = "pending"
        return digest
    if failed:
        digest.state = "failed"
        digest.failure_notes.append(
            _failure_reason(failed[-1].error, digest.group_name)
        )
        return digest
    if tasks:
        digest.state = "failed"
        digest.failure_notes.append(
            f"{digest.group_name}：总结任务已结束但没有生成有效总结"
        )
        return digest
    digest.state = "pending"
    return digest


def build_digest(
    session: Session,
    subscription: EmailSubscription,
    period_start: datetime,
    period_end: datetime,
    *,
    allow_pending: bool = False,
    include_cloud_archive: bool = False,
    now: datetime | None = None,
) -> EmailDigest:
    """Build the digest for one subscription and one period.

    When summaries are still running the digest is not ``ready`` unless
    ``allow_pending`` is set or the grace window has expired.
    """
    config = ConfigService(session)
    current = now or now_utc()
    account = email_repo.get_account(session) or EmailAccount()
    groups = subscription_groups(session, subscription.id)
    digests: list[GroupDigest] = []
    for group in groups:
        if not group.allow_email:
            continue
        digests.append(build_group_digest(
            session, group, period_start, period_end, include_cloud_archive=include_cloud_archive,
        ))

    wait_for_summaries = config.get_bool("email_wait_for_summaries")
    grace = timedelta(minutes=config.get_int("email_pending_grace_minutes"))
    grace_expired = current >= period_end + grace
    pending_groups = [g.group_name for g in digests if g.state == "pending"]
    ready = True
    notes: list[str] = []
    if pending_groups and wait_for_summaries and not allow_pending:
        if grace_expired:
            for group in digests:
                if group.state != "pending":
                    continue
                group.state = "failed"
                group.failure_notes.append(
                    f"{group.group_name}：总结未在等待期限内完成"
                )
            notes.append(
                "部分群的总结未在等待期限内完成，本封邮件按失败状态展示。"
            )
        else:
            ready = False

    active = [g for g in digests if g.active]
    total_messages = sum(g.message_count for g in active)
    recipients = resolve_recipients(session, subscription.id)
    subject_template = (
        subscription.subject_template or config.get_str("email_subject_template")
    )
    draft = EmailDigest(
        subscription_id=subscription.id,
        subscription_name=subscription.name,
        period_start=period_start,
        period_end=period_end,
        groups=digests,
        total_messages=total_messages,
        active_group_count=len(active),
        recipients=recipients,
        body_config=body_config(session, subscription),
        signature=account.signature or "",
        reply_to=account.reply_to or "",
        timezone=account.timezone or local_zone().key,
        subject_template=subject_template,
        ready=ready,
        pending_groups=[] if ready or allow_pending else pending_groups,
        notes=notes,
    )
    return draft
