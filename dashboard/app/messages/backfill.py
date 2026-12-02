from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.timezone import as_utc_naive, now_utc, parse_epoch
from app.database.database import Database
from app.database.models import Group
from app.database.repositories import groups as groups_repo
from app.database.repositories import summaries as summaries_repo
from app.messages.collector import MessageCollector
from app.messages.snowluma_recovery import BackfillStats, SnowLumaRecovery
from app.napcat.client import NapCatClient, NapCatError

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES = 100
STORE_BATCH = 200
EXPLICIT_PAGE_TIMEOUT = 12


class MessageBackfill:
    """Recovers messages missed while the OneBot WebSocket was down.

    OneBot only pushes live events, so messages sent between a disconnect and
    the reconnect never reach this application. Each group keeps a persisted
    watermark (``groups.backfill_cursor_at``); every run walks backwards from
    the newest history page until the watermark is reached. A NULL watermark
    means this group has never been backfilled, so the first run scans the
    configured lookback window for NapCat. Scheduled SnowLuma recovery keeps
    a durable window and pagination checkpoint.

    Walking backwards from the newest page, instead of resuming from an old
    message ID, matters because NapCat cannot resolve message IDs from a
    previous session after a restart.
    """

    def __init__(
        self,
        db: Database,
        client: NapCatClient,
        collector: MessageCollector,
        *,
        serve_summaries: bool = True,
    ) -> None:
        self._db = db
        self._client = client
        self._collector = collector
        self._snowluma = getattr(client, "snowluma", False)
        self._serve_summaries = serve_summaries
        self._last_error = ""
        self._recovery = (
            SnowLumaRecovery(db, client, collector, serve_summaries=serve_summaries)
            if self._snowluma else None
        )

    @property
    def status(self) -> dict[str, Any]:
        return self._recovery.status if self._recovery is not None else {}

    def tasks(self) -> list[dict[str, Any]]:
        return self._recovery.tasks() if self._recovery is not None else []

    async def run_once(
        self, *, lookback_hours: int, from_time: datetime | None = None,
        continuation_only: bool = False,
    ) -> BackfillStats:
        """Use group checkpoints unless a bounded history window is requested."""
        if self._recovery is not None and from_time is None:
            return await self._recovery.run_once(
                lookback_hours=lookback_hours, continuation_only=continuation_only,
            )
        stats = BackfillStats()
        scan_start = as_utc_naive(from_time) if from_time is not None else None
        with self._db.session() as session:
            groups = []
            for group in groups_repo.list_groups(session, enabled_only=True):
                cursor = group.backfill_cursor_at
                groups.append((group.group_id, cursor))
        if self._snowluma and not groups:
            return stats
        try:
            info = await self._client.get_login_info()
            self_id = str(info.get("user_id") or "")
            if self._snowluma and not self_id:
                raise NapCatError("SnowLuma 登录账号无法确认")
        except NapCatError as exc:
            stats.errors = 1
            self._log_error_once(f"OneBot 不可用: {exc}")
            return stats

        run_started = now_utc()
        if self._snowluma:
            # OneBot timestamps have second precision. Include that entire second on retry.
            run_started = run_started.replace(microsecond=0)
        cutoff = run_started - timedelta(hours=max(1, lookback_hours))
        stats.groups = len(groups)
        first_error = ""
        cursors: dict[str, datetime] = {}
        for group_id, cursor in groups:
            earliest = scan_start if scan_start is not None else cursor
            since = max(earliest, cutoff) if earliest is not None else cutoff
            try:
                stored, reached_since = await self._backfill_group(
                    group_id, since, self_id,
                    page_timeout=EXPLICIT_PAGE_TIMEOUT if scan_start is not None else None,
                )
            except NapCatError as exc:
                stats.errors += 1
                first_error = first_error or str(exc)
                logger.debug("群 %s 历史补采失败: %s", group_id, exc)
                continue
            stats.stored += stored
            if not self._snowluma:
                cursors[group_id] = run_started
            elif not reached_since:
                stats.errors += 1
                first_error = first_error or f"群 {group_id} 的 SnowLuma 历史翻页未覆盖补采检查点"
            if not reached_since and not self._snowluma:
                logger.warning("群 %s 历史补采达到单轮上限，更早的消息未完全补齐", group_id)
        if cursors:
            with self._db.session() as session:
                for group_id, cursor in cursors.items():
                    group = session.scalar(
                        select(Group).where(Group.group_id == group_id)
                    )
                    if group is not None and (
                        group.backfill_cursor_at is None or group.backfill_cursor_at < cursor
                    ):
                        group.backfill_cursor_at = cursor
        if first_error:
            self._log_error_once(first_error)
        else:
            self._last_error = ""
        return stats

    async def _backfill_group(
        self, group_id: str, since: datetime, self_id: str, *, page_timeout: int | None = None,
    ) -> tuple[int, bool]:
        events: list[dict[str, Any]] = []
        seen: set[str] = set()
        visited_cursors: set[str] = set()
        cursor: str | int | None = None
        reached_since = False
        found_boundary = False
        for _ in range(MAX_PAGES):
            if self._snowluma:
                try:
                    history_page = self._client.get_group_msg_history(
                        group_id, message_id=cursor, count=PAGE_SIZE
                    )
                    messages = await (
                        asyncio.wait_for(history_page, timeout=page_timeout)
                        if page_timeout is not None else history_page
                    )
                except (NapCatError, TimeoutError) as exc:
                    if not events:
                        if isinstance(exc, TimeoutError):
                            raise NapCatError("SnowLuma 历史接口请求超时") from None
                        raise
                    logger.debug("群 %s 的 SnowLuma 历史翻页中断: %s", group_id, exc)
                    break
            else:
                messages = await self._client.get_group_msg_history(
                    group_id,
                    message_seq=str(cursor) if cursor is not None else None,
                    count=PAGE_SIZE,
                    reverse_order=True,
                )
            if not messages:
                reached_since = not self._snowluma or cursor is None or found_boundary
                break
            for message in messages:
                raw_id = message.get("message_id")
                message_id = str(raw_id) if self._snowluma else str(raw_id or "")
                if not message_id or message_id in seen:
                    continue
                seen.add(message_id)
                if self._snowluma and not message.get("self_id"):
                    message = {**message, "self_id": self_id}
                events.append(message)
            oldest = min(messages, key=lambda item: float(item.get("time") or 0))
            oldest_at = parse_epoch(oldest.get("time"))
            if self._snowluma:
                if oldest_at < since:
                    reached_since = True
                    break
                found_boundary = found_boundary or oldest_at == since
                # A short page can still have older pages on SnowLuma. IDs are
                # opaque and several messages can share the oldest timestamp.
                cursor = next((
                    event["message_id"] for event in messages
                    if event["time"] == oldest["time"]
                    and str(event["message_id"]) not in visited_cursors
                ), None)
                if cursor is None:
                    reached_since = found_boundary
                    break
                visited_cursors.add(str(cursor))
                continue
            if oldest_at <= since:
                reached_since = True
                break
            oldest_id = str(oldest.get("message_id") or "")
            if not oldest_id or oldest_id == cursor or len(messages) < PAGE_SIZE:
                reached_since = True
                break
            cursor = oldest_id

        selected = []
        for event in events:
            if not event.get("time"):
                continue
            timestamp = parse_epoch(event["time"])
            if timestamp > since or (self._snowluma and timestamp == since):
                selected.append(event)
        selected.sort(key=lambda event: float(event.get("time") or 0))
        stored = 0
        for start in range(0, len(selected), STORE_BATCH):
            stored += await self._collector.store_history_messages(
                selected[start : start + STORE_BATCH]
            )
        if stored:
            logger.info("群 %s 补采入库 %s 条历史消息", group_id, stored)
        if stored and self._serve_summaries:
            with self._db.session() as session:
                requeued = summaries_repo.requeue_empty_tasks_with_messages(
                    session, group_id
                )
            if requeued:
                logger.info("群 %s 补采后重新排队 %s 个空周期总结", group_id, requeued)
        return stored, reached_since

    def _log_error_once(self, message: str) -> None:
        if message != self._last_error:
            self._last_error = message
            logger.warning("历史补采暂不可用：%s", message)
