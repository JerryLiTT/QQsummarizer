from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from collections.abc import Awaitable, Callable

from app.core.exceptions import (
    AuthExpired,
    ConfigurationError,
    PermanentSendFailure,
    SendFailed,
    UncertainDelivery,
    ValidationError,
)
from app.core.timezone import Period, now_utc, period_for, periods_between
from app.database.database import Database
from app.database.models import EmailSendTask
from app.database.repositories import emails as email_repo
from app.senders.email.digest_builder import EmailDigest, build_digest
from app.senders.email.email_renderer import render_email
from app.senders.email.graph_client import GraphClient
from app.senders.email.idempotency import auto_key, manual_key
from app.senders.email.oauth_manager import OAuthManager
from app.senders.email.retry_policy import delay_for
from app.senders.email.subscription_service import (
    normalize_email,
    resolve_recipients,
)
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]

AUTH_NOTICE_COOLDOWN = timedelta(minutes=30)


@dataclass
class EnqueueOutcome:
    task: EmailSendTask | None
    digest: EmailDigest
    created: bool = False


class EmailSendTaskService:
    def __init__(
        self,
        db: Database,
        oauth: OAuthManager,
        graph: GraphClient,
        *,
        notifier: Notifier | None = None,
    ) -> None:
        self._db = db
        self._oauth = oauth
        self._graph = graph
        self._notifier = notifier
        self._last_auth_notice: datetime | None = None

    def set_notifier(self, notifier: Notifier) -> None:
        self._notifier = notifier

    # ------------------------------------------------------------------ enqueue

    def enqueue_period(
        self,
        subscription_id: int,
        period_start: datetime,
        period_end: datetime,
        *,
        is_manual: bool = False,
        allow_pending: bool | None = None,
    ) -> EnqueueOutcome:
        with self._db.session() as session:
            config = ConfigService(session)
            if not config.get_bool("email_global_enabled"):
                raise ConfigurationError("全局 Email 发送已停用")
            subscription = email_repo.get_subscription(session, subscription_id)
            if subscription is None:
                raise ValidationError("邮件订阅不存在")
            if not subscription.enabled and not is_manual:
                raise ValidationError("邮件订阅已停用")
            waiting_allowed = bool(is_manual) if allow_pending is None else allow_pending
            digest = build_digest(
                session,
                subscription,
                period_start,
                period_end,
                allow_pending=waiting_allowed,
                include_cloud_archive=is_manual,
            )
            if not digest.ready:
                return EnqueueOutcome(task=None, digest=digest)
            recipients = digest.recipients
            if not recipients.get("to"):
                raise ValidationError("订阅至少需要一个 To 收件人才能发送邮件")
            rendered = render_email(digest)
            key = (
                manual_key(
                    subscription.id, period_start, period_end, digest.versions
                )
                if is_manual
                else auto_key(
                    subscription.id, period_start, period_end, digest.versions
                )
            )
            max_retries = config.get_int("email_max_retries")
            task, created = email_repo.create_email_task(
                session,
                subscription_id=subscription.id,
                period_start=period_start,
                period_end=period_end,
                subject=rendered.subject,
                body_html=rendered.body_html,
                body_text=rendered.body_text,
                total_messages=digest.total_messages,
                active_group_count=digest.active_group_count,
                status="queued",
                max_retries=max_retries,
                idempotency_key=key,
                is_manual=is_manual,
            )
            session.refresh(task)
            return EnqueueOutcome(task=task, digest=digest, created=created)

    def enqueue_due(self, now: datetime | None = None) -> int:
        """Create automatic email tasks for completed digest periods."""
        current = now or now_utc()
        created = 0
        with self._db.session() as session:
            config = ConfigService(session)
            if not config.get_bool("scheduler_enabled"):
                return 0
            if not config.get_bool("email_global_enabled"):
                return 0
            period_minutes = config.get_int("email_digest_period_minutes")
            backfill_limit = max(1, config.get_int("email_backfill_periods"))
            subscriptions = email_repo.list_subscriptions(session, enabled_only=True)
            plans: list[tuple[int, list[Period]]] = []
            for subscription in subscriptions:
                latest = email_repo.latest_auto_task(session, subscription.id)
                current_period = period_for(current, period_minutes)
                if latest is None:
                    start = current_period.start - timedelta(minutes=period_minutes)
                    candidates = [
                        Period(start, start + timedelta(minutes=period_minutes))
                    ]
                else:
                    candidates = periods_between(
                        latest.period_end, current_period.start, period_minutes
                    )
                plans.append((subscription.id, candidates[-backfill_limit:]))
        for subscription_id, candidates in plans:
            for period in candidates:
                try:
                    outcome = self.enqueue_period(
                        subscription_id, period.start, period.end
                    )
                except (ValidationError, ConfigurationError) as exc:
                    logger.warning(
                        "未能创建自动邮件任务 subscription=%s: %s",
                        subscription_id,
                        exc,
                    )
                    break
                if outcome.task is not None and outcome.created:
                    created += 1
                if not outcome.digest.ready:
                    # Later periods wait until the summaries for this period finish.
                    break
        return created

    # ------------------------------------------------------------------- send

    def get_task(self, task_id: int) -> EmailSendTask | None:
        with self._db.session() as session:
            return session.get(EmailSendTask, task_id)

    def list_tasks(
        self,
        *,
        status: str | None = None,
        subscription_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[EmailSendTask], int]:
        with self._db.session() as session:
            return email_repo.list_email_tasks(
                session,
                status=status,
                subscription_id=subscription_id,
                limit=limit,
                offset=offset,
            )

    def _claim_next(self) -> EmailSendTask | None:
        with self._db.session() as session:
            task = email_repo.claim_next_email_task(session)
            if task is not None:
                session.refresh(task)
            return task

    async def process_next(self) -> bool:
        with self._db.session() as session:
            if not ConfigService(session).get_bool("email_global_enabled"):
                return False
        task = self._claim_next()
        if task is None:
            return False

        try:
            token = await self._oauth.get_token()
        except AuthExpired as exc:
            await self._pause_for_reauth(task.id, str(exc))
            return True
        except ConfigurationError as exc:
            self._hold_task(task.id, str(exc), kind="configuration")
            logger.error("Email 发送配置不完整：%s", exc)
            return True

        with self._db.session() as session:
            stored = session.get(EmailSendTask, task.id)
            if stored is None:
                return True
            recipients = resolve_recipients(session, stored.subscription_id)
            account = email_repo.get_account(session)
            reply_to = (
                normalize_email(account.reply_to) if account and account.reply_to else None
            )
            subject = stored.subject
            body_html = stored.body_html
            to = recipients.get("to") or []
            cc = recipients.get("cc") or []
            bcc = recipients.get("bcc") or []
            if not to:
                email_repo.mark_email_failed(
                    session,
                    stored,
                    "订阅缺少 To 收件人",
                    kind="no_recipients",
                )
                failure = stored
            else:
                failure = None
        if failure is not None:
            await self._notify_failure(failure)
            return True

        try:
            await self._graph.send_mail(
                token,
                subject=subject,
                body_html=body_html,
                to=to,
                cc=cc,
                bcc=bcc,
                reply_to=reply_to,
            )
        except AuthExpired as exc:
            await self._pause_for_reauth(task.id, str(exc))
            return True
        except PermanentSendFailure as exc:
            failure = self._mark_failure(task.id, str(exc), kind="permanent")
            if failure is not None:
                await self._notify_failure(failure)
            return True
        except UncertainDelivery as exc:
            failure = self._handle_uncertain(task.id, str(exc))
            if failure is not None:
                await self._notify_failure(failure)
            return True
        except SendFailed as exc:
            failure = self._handle_retry(
                task.id, str(exc), kind="transient", retry_after=exc.retry_after
            )
            if failure is not None:
                await self._notify_failure(failure)
            return True
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Email 发送出现未预期错误 task=%s", task.id)
            failure = self._handle_retry(
                task.id, f"{type(exc).__name__}: {exc}", kind="unexpected"
            )
            if failure is not None:
                await self._notify_failure(failure)
            return True

        with self._db.session() as session:
            stored = session.get(EmailSendTask, task.id)
            if stored is not None:
                email_repo.mark_email_accepted(session, stored)
        self._last_auth_notice = None
        return True

    def _handle_uncertain(self, task_id: int, error: str) -> EmailSendTask | None:
        with self._db.session() as session:
            config = ConfigService(session)
            retry_uncertain = config.get_bool("email_retry_uncertain")
        if not retry_uncertain:
            return self._mark_failure(
                task_id,
                f"{error}（Graph 是否已接受请求无法确认，可能存在重复邮件风险）",
                kind="uncertain",
            )
        return self._handle_retry(
            task_id,
            f"{error}（结果不确定，重试可能产生重复邮件）",
            kind="uncertain",
        )

    def _handle_retry(
        self,
        task_id: int,
        error: str,
        *,
        kind: str,
        retry_after: float | None = None,
    ) -> EmailSendTask | None:
        failure: EmailSendTask | None = None
        with self._db.session() as session:
            task = session.get(EmailSendTask, task_id)
            if task is None:
                return None
            task.last_error = error[:4000]
            task.failure_kind = kind
            if task.retry_count < task.max_retries:
                task.retry_count += 1
                task.status = "retrying"
                delay = delay_for(task.retry_count, retry_after)
                task.retry_after_at = now_utc() + timedelta(seconds=delay)
            else:
                task.status = "failed"
                task.retry_after_at = None
                failure = task
        return failure

    def _mark_failure(
        self, task_id: int, error: str, *, kind: str
    ) -> EmailSendTask | None:
        with self._db.session() as session:
            task = session.get(EmailSendTask, task_id)
            if task is None:
                return None
            email_repo.mark_email_failed(session, task, error, kind=kind)
            return task

    def _hold_task(self, task_id: int, error: str, *, kind: str) -> None:
        with self._db.session() as session:
            task = session.get(EmailSendTask, task_id)
            if task is not None:
                task.status = "queued"
                task.last_error = error[:4000]
                task.failure_kind = kind
                task.retry_after_at = None

    async def _pause_for_reauth(self, task_id: int, error: str) -> None:
        self._hold_task(task_id, error, kind="auth")
        self._oauth.mark_needs_reauth(error)
        logger.warning("Outlook 需要重新授权，自动邮件发送已暂停")
        if self._last_auth_notice is not None:
            if now_utc() - self._last_auth_notice < AUTH_NOTICE_COOLDOWN:
                return
        self._last_auth_notice = now_utc()
        if self._notifier is not None:
            try:
                await self._notifier(
                    "【Email服务异常】\n\n"
                    "Outlook需要重新授权。\n\n"
                    "Email自动发送已暂停。\n"
                    "请在管理面板重新连接Outlook。"
                )
            except Exception:
                logger.warning("Outlook 重新授权通知未能发出", exc_info=True)

    async def _notify_failure(self, task: EmailSendTask) -> None:
        if self._notifier is None:
            return
        try:
            await self._notifier(
                "【邮件发送失败】\n\n"
                f"订阅ID：{task.subscription_id}\n"
                f"主题：{task.subject[:200]}\n"
                f"原因：{task.last_error[:500]}"
            )
        except Exception:
            logger.warning("邮件失败通知未能发出", exc_info=True)

    def retry_task(self, task_id: int) -> EmailSendTask:
        with self._db.session() as session:
            task = session.get(EmailSendTask, task_id)
            if task is None:
                raise ValidationError("邮件发送任务不存在")
            if task.status in ("sending", "graph_accepted"):
                raise ValidationError("该任务当前状态不能重试")
            task.status = "queued"
            task.retry_count = 0
            task.retry_after_at = None
            task.last_error = ""
            task.failure_kind = ""
            session.flush()
            session.refresh(task)
            return task

    def cancel_task(self, task_id: int) -> EmailSendTask:
        with self._db.session() as session:
            task = session.get(EmailSendTask, task_id)
            if task is None:
                raise ValidationError("邮件发送任务不存在")
            if task.status == "graph_accepted":
                raise ValidationError("Graph 已接受的任务不能取消")
            task.status = "failed"
            task.last_error = "管理员取消"
            task.failure_kind = "cancelled"
            task.retry_after_at = None
            session.flush()
            session.refresh(task)
            return task

    def preview(
        self, subscription_id: int, period_start: datetime, period_end: datetime
    ) -> dict[str, Any]:
        with self._db.session() as session:
            subscription = email_repo.get_subscription(session, subscription_id)
            if subscription is None:
                raise ValidationError("邮件订阅不存在")
            digest = build_digest(
                session,
                subscription,
                period_start,
                period_end,
                allow_pending=True,
                include_cloud_archive=True,
            )
            rendered = render_email(digest)
            return {
                "subject": rendered.subject,
                "body_html": rendered.body_html,
                "body_text": rendered.body_text,
                "total_messages": digest.total_messages,
                "active_group_count": digest.active_group_count,
                "groups": [
                    {
                        "group_id": group.group_id,
                        "group_name": group.group_name,
                        "state": group.state,
                        "message_count": group.message_count,
                        "failure_notes": group.failure_notes,
                    }
                    for group in digest.groups
                ],
                "recipients": digest.recipients,
            }

    async def send_test(self, recipient: str) -> None:
        address = normalize_email(recipient)
        if not address or "@" not in address:
            raise ValidationError("测试收件人邮箱格式不正确")
        token = await self._oauth.get_token()
        html_body = (
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head>"
            "<body style=\"font-family:'Microsoft YaHei',Arial,sans-serif;font-size:14px;\">"
            "<p>这是一封来自 QQSummarizer 的测试邮件。</p>"
            "<p>收到此邮件说明 Microsoft Graph 授权与发送链路可用。</p>"
            "</body></html>"
        )
        await self._graph.send_mail(
            token,
            subject="【QQSummarizer】测试邮件",
            body_html=html_body,
            to=[address],
        )
