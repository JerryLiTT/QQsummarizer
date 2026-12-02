from __future__ import annotations

import logging

from sqlalchemy import select

from app.core.timezone import now_utc
from app.database.database import Database
from app.database.models import (
    EmailSendTask,
    QQSendTask,
    SummaryChunk,
    SummaryTask,
)
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

UNCERTAIN_NOTE = "应用重启时发送状态未知，可能已经发送，请人工确认后再决定是否重试"


def recover_on_startup(db: Database) -> dict[str, int]:
    counts = {
        "summary_tasks": 0,
        "summary_chunks": 0,
        "qq_tasks": 0,
        "email_tasks": 0,
    }
    with db.session() as session:
        retry_uncertain = ConfigService(session).get_bool("email_retry_uncertain")

        tasks = list(
            session.scalars(
                select(SummaryTask).where(
                    SummaryTask.status == "running", SummaryTask.cloud_job_id.is_(None)
                )
            )
        )
        for task in tasks:
            task.status = "queued"
            task.finished_at = None
            task.error = "应用重启，任务已重新排队"
            counts["summary_tasks"] += 1

        chunks = list(
            session.scalars(
                select(SummaryChunk).where(SummaryChunk.status == "running")
            )
        )
        for chunk in chunks:
            chunk.status = "pending"
            counts["summary_chunks"] += 1

        qq_tasks = list(
            session.scalars(select(QQSendTask).where(QQSendTask.status == "sending"))
        )
        for task in qq_tasks:
            task.status = "failed"
            task.last_error = UNCERTAIN_NOTE
            task.retry_after_at = None
            counts["qq_tasks"] += 1

        email_tasks = list(
            session.scalars(
                select(EmailSendTask).where(EmailSendTask.status == "sending")
            )
        )
        for task in email_tasks:
            if retry_uncertain and task.retry_count < task.max_retries:
                task.retry_count += 1
                task.status = "retrying"
                task.failure_kind = "uncertain"
                task.last_error = UNCERTAIN_NOTE
                task.retry_after_at = now_utc()
            else:
                task.status = "failed"
                task.failure_kind = "uncertain"
                task.last_error = UNCERTAIN_NOTE
                task.retry_after_at = None
            counts["email_tasks"] += 1

    total = sum(counts.values())
    if total:
        logger.warning("启动恢复处理了 %s 个遗留任务: %s", total, counts)
    return counts
