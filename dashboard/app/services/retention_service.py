from __future__ import annotations

import calendar
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy import delete

from app.core.timezone import as_local, as_utc_naive, local_to_utc, now_utc
from app.database.database import Database
from app.database.models import EmailSendTask, QQSendTask, SummaryTask
from app.database.repositories import messages as message_repo
from app.database.repositories import system as system_repo
from app.media.quota_manager import QuotaManager
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]


def months_ago(moment: datetime, months: int) -> datetime:
    local = as_local(moment)
    total = local.year * 12 + (local.month - 1) - max(0, months)
    year, month_index = divmod(total, 12)
    month = month_index + 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local_to_utc(local.replace(year=year, month=month, day=day))


class RetentionService:
    def __init__(
        self,
        db: Database,
        *,
        quota: QuotaManager,
        log_dir: Path,
        notifier: Notifier | None = None,
    ) -> None:
        self._db = db
        self._quota = quota
        self._log_dir = log_dir
        self._notifier = notifier

    def set_notifier(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def _is_due(self, last_run: str) -> bool:
        if not last_run:
            return True
        try:
            previous = datetime.fromisoformat(last_run)
        except ValueError:
            return True
        previous = as_utc_naive(previous)
        current_local = as_local(now_utc())
        previous_local = as_local(previous)
        return (current_local.year, current_local.month) != (
            previous_local.year,
            previous_local.month,
        )

    async def run_if_due(self) -> dict[str, object] | None:
        with self._db.session() as session:
            last_run = ConfigService(session).get_str("last_retention_run")
        if not self._is_due(last_run):
            return None
        return await self.run()

    async def run(self) -> dict[str, object]:
        now = now_utc()
        with self._db.session() as session:
            config = ConfigService(session)
            message_months = config.get_int("message_retention_months")
            media_months = config.get_int("media_retention_months")
            task_months = config.get_int("task_retention_months")
            log_months = config.get_int("log_retention_months")
            message_cutoff = months_ago(now, message_months)
            deleted_messages = message_repo.delete_expired_messages(
                session, message_cutoff
            )
            deleted_tasks = 0
            task_cutoff = months_ago(now, task_months)
            for model in (QQSendTask, EmailSendTask, SummaryTask):
                stmt = delete(model).where(model.created_at < task_cutoff)
                if model is SummaryTask:
                    stmt = stmt.where(SummaryTask.cloud_job_id.is_(None))
                result = session.execute(stmt)
                deleted_tasks += int(result.rowcount or 0)
            system_repo.set_config(
                session,
                "last_retention_run",
                now.isoformat(),
                "上次数据清理时间（内部）",
            )
            system_repo.add_audit(
                session,
                user=None,
                action="retention_cleanup",
                object_type="system",
                details={
                    "deleted_messages": deleted_messages,
                    "deleted_tasks": deleted_tasks,
                    "message_cutoff": message_cutoff.isoformat(),
                },
            )

        media_cutoff = months_ago(now, media_months)
        deleted_media = self._quota.delete_older_than(media_cutoff)
        stale_logs = self._stale_logs(months_ago(now, log_months))
        result: dict[str, object] = {
            "deleted_messages": deleted_messages,
            "deleted_media": deleted_media,
            "deleted_tasks": deleted_tasks,
            "stale_logs": [path.name for path in stale_logs],
            "ran_at": now.isoformat(),
        }
        logger.info("月度数据清理完成: %s", result)
        if stale_logs and self._notifier is not None:
            names = "、".join(path.name for path in stale_logs[:10])
            try:
                await self._notifier(
                    "【日志保留提醒】\n\n"
                    f"以下日志文件已超过 {log_months} 个月：\n{names}\n\n"
                    "日志不会自动删除，请管理员确认后手动清理。"
                )
            except Exception:
                logger.warning("日志保留提醒发送失败", exc_info=True)
        return result

    def _stale_logs(self, cutoff: datetime) -> list[Path]:
        if not self._log_dir.exists():
            return []
        threshold = cutoff.timestamp()
        rows: list[Path] = []
        for path in sorted(self._log_dir.glob("*")):
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime < threshold:
                    rows.append(path)
            except OSError:
                continue
        return rows
