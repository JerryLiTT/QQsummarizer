from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select

from app.core.exceptions import ConfigurationError, ValidationError
from app.core.timezone import now_utc
from app.database.database import Database
from app.database.models import Group, QQSendTask, Summary
from app.napcat.client import NapCatClient, NapCatError
from app.senders.qq.qq_renderer import render_qq_summary, split_qq_message
from app.senders.qq.qq_retry import backoff_seconds
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]


class QQSendTaskService:
    def __init__(
        self,
        db: Database,
        client: NapCatClient,
        *,
        notifier: Notifier | None = None,
    ) -> None:
        self._db = db
        self._client = client
        self._notifier = notifier

    def set_notifier(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def _render_and_split(self, summary: Summary, group_name: str) -> tuple[str, list[dict[str, Any]]]:
        text = render_qq_summary(
            group_name=group_name,
            short_summary=summary.short_summary,
            focus_points=summary.focus_points_json or [],
            media_info=summary.media_info_json or {},
        )
        with self._db.session() as session:
            max_chars = ConfigService(session).get_int("qq_message_max_length")
        parts = split_qq_message(text, max_chars)
        return text, [
            {"text": part, "sent": False, "message_id": ""} for part in parts
        ]

    def enqueue_for_summary(
        self,
        summary_id: int,
        *,
        recipient_qq: str | None = None,
        is_manual: bool = False,
        idempotency_key: str | None = None,
    ) -> QQSendTask:
        with self._db.session() as session:
            config = ConfigService(session)
            summary = session.get(Summary, summary_id)
            if summary is None:
                raise ValidationError("总结不存在")
            group = session.scalar(
                select(Group).where(Group.group_id == summary.group_id)
            )
            group_name = group.group_name if group else summary.group_id
            recipient = (recipient_qq or config.get_str("qq_default_recipient")).strip()
            if not recipient:
                raise ConfigurationError(
                    "未配置 QQ 接收人，请在系统设置中填写默认 QQ 号或在发送时指定"
                )
            if not recipient.isdigit():
                raise ValidationError("QQ 接收人必须是数字 QQ 号")
            if not config.get_bool("qq_global_enabled"):
                raise ConfigurationError("全局 QQ 发送已停用")
            max_retries = config.get_int("qq_max_retries")
            key = idempotency_key or (
                f"qq:manual:{uuid.uuid4().hex}"
                if is_manual
                else f"qq:{summary.id}:{recipient}"
            )
            existing = session.scalar(
                select(QQSendTask).where(QQSendTask.idempotency_key == key)
            )
            if existing is not None:
                return existing
            text, parts = self._render_and_split(summary, group_name)
            task = QQSendTask(
                summary_id=summary.id,
                recipient_qq=recipient,
                status="queued",
                max_retries=max_retries,
                message_payload={"parts": parts, "sent_count": 0, "preview": text[:2000]},
                idempotency_key=key,
                is_manual=is_manual,
            )
            session.add(task)
            session.flush()
            session.refresh(task)
            return task

    def get_task(self, task_id: int) -> QQSendTask | None:
        with self._db.session() as session:
            return session.get(QQSendTask, task_id)

    def list_tasks(
        self, *, status: str | None = None, limit: int = 100, offset: int = 0
    ) -> tuple[list[QQSendTask], int]:
        from sqlalchemy import func

        with self._db.session() as session:
            conditions = []
            if status:
                conditions.append(QQSendTask.status == status)
            total = int(
                session.scalar(
                    select(func.count()).select_from(QQSendTask).where(*conditions)
                )
                or 0
            )
            rows = list(
                session.scalars(
                    select(QQSendTask)
                    .where(*conditions)
                    .order_by(QQSendTask.created_at.desc(), QQSendTask.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            return rows, total

    def _claim_next(self) -> QQSendTask | None:
        with self._db.session() as session:
            now = now_utc()
            task = session.scalar(
                select(QQSendTask)
                .where(
                    or_(
                        QQSendTask.status == "queued",
                        (
                            (QQSendTask.status == "retrying")
                            & (
                                (QQSendTask.retry_after_at.is_(None))
                                | (QQSendTask.retry_after_at <= now)
                            )
                        ),
                    )
                )
                .order_by(QQSendTask.created_at, QQSendTask.id)
                .limit(1)
            )
            if task is None:
                return None
            task.status = "sending"
            session.flush()
            session.refresh(task)
            return task

    async def process_next(self) -> bool:
        with self._db.session() as session:
            if not ConfigService(session).get_bool("qq_global_enabled"):
                return False
        task = self._claim_next()
        if task is None:
            return False
        payload = dict(task.message_payload or {})
        parts = list(payload.get("parts") or [])
        sent_count = int(payload.get("sent_count") or 0)
        try:
            for index in range(sent_count, len(parts)):
                part = parts[index]
                if part.get("sent"):
                    continue
                message_id = await self._client.send_private_msg(
                    task.recipient_qq, str(part.get("text") or "")
                )
                part["sent"] = True
                part["message_id"] = message_id
                payload["sent_count"] = index + 1
                with self._db.session() as session:
                    stored = session.get(QQSendTask, task.id)
                    if stored is None:
                        return True
                    stored.message_payload = {
                        **(stored.message_payload or {}),
                        "parts": parts,
                        "sent_count": index + 1,
                    }
                    stored.message_id = message_id
            with self._db.session() as session:
                stored = session.get(QQSendTask, task.id)
                if stored is not None:
                    stored.status = "sent"
                    stored.sent_at = now_utc()
                    stored.last_error = ""
                    stored.retry_after_at = None
            return True
        except NapCatError as exc:
            logger.warning("QQ 发送失败 task=%s: %s", task.id, exc)
            failure_notice: QQSendTask | None = None
            with self._db.session() as session:
                stored = session.get(QQSendTask, task.id)
                if stored is None:
                    return True
                stored.message_payload = {
                    **(stored.message_payload or {}),
                    "parts": parts,
                    "sent_count": int(payload.get("sent_count") or sent_count),
                }
                stored.last_error = str(exc)[:4000]
                if stored.retry_count < stored.max_retries:
                    stored.status = "retrying"
                    stored.retry_count += 1
                    delay = backoff_seconds(stored.retry_count)
                    stored.retry_after_at = now_utc() + timedelta(seconds=delay)
                else:
                    stored.status = "failed"
                    stored.retry_after_at = None
                    failure_notice = stored
            if failure_notice is not None:
                await self._notify_failure(failure_notice)
            return True
        except Exception as exc:
            logger.exception("QQ 发送出现未预期错误 task=%s", task.id)
            failure_notice = None
            with self._db.session() as session:
                stored = session.get(QQSendTask, task.id)
                if stored is not None:
                    stored.status = "failed"
                    stored.last_error = f"{type(exc).__name__}: {exc}"[:4000]
                    failure_notice = stored
            if failure_notice is not None:
                await self._notify_failure(failure_notice)
            return True

    async def _notify_failure(self, task: QQSendTask) -> None:
        if self._notifier is None:
            return
        try:
            await self._notifier(
                "【QQ发送失败】\n\n"
                f"总结ID：{task.summary_id}\n"
                f"接收人：{task.recipient_qq}\n"
                f"原因：{task.last_error[:500]}"
            )
        except Exception:
            logger.warning("QQ 发送失败通知未能发出", exc_info=True)

    def retry_task(self, task_id: int) -> QQSendTask:
        with self._db.session() as session:
            task = session.get(QQSendTask, task_id)
            if task is None:
                raise ValidationError("QQ 发送任务不存在")
            if task.status == "sending":
                raise ValidationError("任务正在发送中，不能重试")
            task.status = "queued"
            task.retry_after_at = None
            task.last_error = ""
            session.flush()
            session.refresh(task)
            return task

    def cancel_task(self, task_id: int) -> QQSendTask:
        with self._db.session() as session:
            task = session.get(QQSendTask, task_id)
            if task is None:
                raise ValidationError("QQ 发送任务不存在")
            if task.status == "sent":
                raise ValidationError("已发送任务不能取消")
            task.status = "failed"
            task.last_error = "管理员取消"
            task.retry_after_at = None
            session.flush()
            session.refresh(task)
            return task
