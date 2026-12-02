from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.timezone import now_utc, parse_epoch
from app.database.database import Database
from app.database.models import Group
from app.database.repositories import groups as groups_repo
from app.database.repositories import summaries as summaries_repo
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatClient, NapCatError

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES = 100
STORE_BATCH = 200


@dataclass
class BackfillStats:
    groups: int = 0
    stored: int = 0
    errors: int = 0


class MessageBackfill:
    """Recovers messages missed while the OneBot WebSocket was down.

    OneBot only pushes live events, so messages sent between a disconnect and
    the reconnect never reach this application. Each group keeps a persisted
    watermark (``groups.backfill_cursor_at``); every run walks backwards from
    the newest history page until the watermark is reached. A NULL watermark
    means this group has never been backfilled, so the first run scans the
    configured lookback window to recover any existing gap.

    Walking backwards from the newest page, instead of resuming from an old
    message ID, matters because NapCat cannot resolve message IDs from a
    previous session after a restart.
    """

    def __init__(
        self, db: Database, client: NapCatClient, collector: MessageCollector
    ) -> None:
        self._db = db
        self._client = client
        self._collector = collector
        self._last_error = ""

    async def run_once(self, *, lookback_hours: int) -> BackfillStats:
        stats = BackfillStats()
        try:
            await self._client.get_login_info()
        except NapCatError as exc:
            stats.errors = 1
            self._log_error_once(f"NapCat 不可用: {exc}")
            return stats

        run_started = now_utc()
        cutoff = run_started - timedelta(hours=max(1, lookback_hours))
        with self._db.session() as session:
            groups = [
                (group.group_id, group.backfill_cursor_at)
                for group in groups_repo.list_groups(session, enabled_only=True)
            ]
        stats.groups = len(groups)
        first_error = ""
        cursors: dict[str, datetime] = {}
        for group_id, cursor in groups:
            since = max(cursor, cutoff) if cursor is not None else cutoff
            try:
                stored, reached_since = await self._backfill_group(group_id, since)
            except NapCatError as exc:
                stats.errors += 1
                first_error = first_error or str(exc)
                logger.debug("群 %s 历史补采失败: %s", group_id, exc)
                continue
            stats.stored += stored
            cursors[group_id] = run_started
            if not reached_since:
                logger.warning(
                    "群 %s 历史补采达到单轮上限，更早的消息未完全补齐", group_id
                )
        if cursors:
            with self._db.session() as session:
                for group_id, cursor in cursors.items():
                    group = session.scalar(
                        select(Group).where(Group.group_id == group_id)
                    )
                    if group is not None:
                        group.backfill_cursor_at = cursor
        if first_error:
            self._log_error_once(first_error)
        else:
            self._last_error = ""
        return stats

    async def _backfill_group(self, group_id: str, since: datetime) -> tuple[int, bool]:
        events: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: str | None = None
        reached_since = False
        for _ in range(MAX_PAGES):
            messages = await self._client.get_group_msg_history(
                group_id,
                message_seq=cursor,
                count=PAGE_SIZE,
                reverse_order=True,
            )
            if not messages:
                reached_since = True
                break
            for message in messages:
                message_id = str(message.get("message_id") or "")
                if not message_id or message_id in seen:
                    continue
                seen.add(message_id)
                events.append(message)
            oldest = min(messages, key=lambda item: float(item.get("time") or 0))
            if parse_epoch(oldest.get("time")) <= since:
                reached_since = True
                break
            oldest_id = str(oldest.get("message_id") or "")
            if not oldest_id or oldest_id == cursor or len(messages) < PAGE_SIZE:
                reached_since = True
                break
            cursor = oldest_id

        selected = [
            event
            for event in events
            if event.get("time") and parse_epoch(event.get("time")) > since
        ]
        selected.sort(key=lambda event: float(event.get("time") or 0))
        stored = 0
        for start in range(0, len(selected), STORE_BATCH):
            stored += await self._collector.store_history_messages(
                selected[start : start + STORE_BATCH]
            )
        if stored:
            logger.info("群 %s 补采入库 %s 条历史消息", group_id, stored)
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
