from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.ai.provider_manager import ProviderManager
from app.core.timezone import now_utc
from app.database.database import Database
from app.media.downloader import MediaDownloader
from app.media.quota_manager import QuotaManager
from app.scheduler.task_queue import enqueue_due_tasks
from app.senders.email.email_sender import EmailSendTaskService
from app.senders.qq.qq_sender import QQSendTaskService
from app.services.retention_service import RetentionService
from app.summarization.summary_service import SummaryService

logger = logging.getLogger(__name__)


class Scheduler:
    """DB-backed periodic scheduling with separate summary and delivery loops.

    All state lives in SQLite, so a restart resumes whatever was queued.
    """

    QUEUE_INTERVAL = 30.0
    SUMMARY_INTERVAL = 5.0
    DELIVERY_INTERVAL = 5.0
    QUOTA_INTERVAL = 3600.0
    RETENTION_INTERVAL = 6 * 3600.0

    def __init__(
        self,
        db: Database,
        *,
        providers: ProviderManager,
        summaries: SummaryService,
        qq: QQSendTaskService,
        email: EmailSendTaskService,
        media: MediaDownloader,
        quota: QuotaManager,
        retention: RetentionService,
        serve_summaries: bool = True,
    ) -> None:
        self._db = db
        self._providers = providers
        self._summaries = summaries
        self._qq = qq
        self._email = email
        self._media = media
        self._quota = quota
        self._retention = retention
        self._serve_summaries = serve_summaries
        self._stop = asyncio.Event()
        self._loops: list[asyncio.Task[None]] = []
        self._started_at = None
        self._last_summary_at = None
        self._last_delivery_at = None
        self._last_quota_at = 0.0
        self._last_retention_at = 0.0
        self._browser_warned = False

    @property
    def running(self) -> bool:
        return bool(self._loops) and not self._stop.is_set()

    async def start(self) -> None:
        if self._loops:
            return
        self._stop.clear()
        self._started_at = now_utc()
        self._loops = [
            asyncio.create_task(
                self._loop("queue", self._queue_worker, self.QUEUE_INTERVAL)
            ),
        ]
        if self._serve_summaries:
            self._loops.append(
                asyncio.create_task(
                    self._loop("summary", self._summary_worker, self.SUMMARY_INTERVAL)
                )
            )
        self._loops.append(
            asyncio.create_task(
                self._loop("delivery", self._delivery_worker, self.DELIVERY_INTERVAL)
            )
        )
        logger.info("调度器已启动")

    async def stop(self) -> None:
        if not self._loops:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(
                asyncio.gather(*self._loops, return_exceptions=True), timeout=20
            )
        except asyncio.TimeoutError:
            logger.warning("调度器停止超时，正在取消后台循环")
            for task in self._loops:
                task.cancel()
            await asyncio.gather(*self._loops, return_exceptions=True)
        self._loops.clear()
        logger.info("调度器已停止")

    async def _loop(self, name: str, worker, interval: float) -> None:
        while not self._stop.is_set():
            try:
                await worker()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("%s 调度循环出现异常", name)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _queue_worker(self) -> None:
        if self._serve_summaries:
            await asyncio.to_thread(enqueue_due_tasks, self._db)
        await asyncio.to_thread(self._email.enqueue_due)
        now = time.monotonic()
        if now - self._last_quota_at >= self.QUOTA_INTERVAL:
            self._last_quota_at = now
            await asyncio.to_thread(self._quota.enforce)
        if now - self._last_retention_at >= self.RETENTION_INTERVAL:
            self._last_retention_at = now
            await self._retention.run_if_due()

    async def _summary_worker(self) -> None:
        if not self._serve_summaries or self._providers.paused:
            return
        if not self._providers.browser_available:
            if not self._browser_warned:
                logger.error("AI 浏览器不可用，自动总结暂停，等待浏览器恢复")
                self._browser_warned = True
            return
        self._browser_warned = False
        summary = await self._summaries.process_next()
        if summary is not None:
            self._last_summary_at = now_utc()

    async def _delivery_worker(self) -> None:
        for _ in range(5):
            if not await self._qq.process_next():
                break
        for _ in range(3):
            if not await self._email.process_next():
                break
        await self._media.process_pending(5)
        self._last_delivery_at = now_utc()

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "started_at": self._started_at.isoformat() if self._started_at else None,
            "last_summary_at": (
                self._last_summary_at.isoformat() if self._last_summary_at else None
            ),
            "last_delivery_at": (
                self._last_delivery_at.isoformat() if self._last_delivery_at else None
            ),
            "loops": len(self._loops),
        }
