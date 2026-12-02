from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.timezone import now_utc, parse_epoch
from app.database.database import Database
from app.database.models import Group, SystemConfig
from app.database.repositories import groups as groups_repo
from app.database.repositories import summaries as summaries_repo
from app.database.repositories import system as system_repo
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatClient, NapCatError

logger = logging.getLogger(__name__)
TASK_PREFIX = "snowluma_history_task:"
PAGES_PER_PASS = 8
PAGE_SIZE = 100
PAGE_TIMEOUT = 12


@dataclass
class BackfillStats:
    groups: int = 0
    stored: int = 0
    errors: int = 0
    pending: int = 0
    waiting: bool = False


@dataclass
class RecoveryTask:
    from_at: str
    through_at: str
    state: str = "pending"
    anchor: str | int | None = None
    anchor_at: str | None = None
    recent_anchors: list[str] = field(default_factory=list)
    previously_empty: bool = False
    oldest_at: str | None = None
    stored: int = 0
    retries: int = 0
    error: str = ""
    retry_at: str | None = None
    updated_at: str | None = None

    def public(self) -> dict[str, Any]:
        values = asdict(self)
        del values["anchor"], values["anchor_at"], values["recent_anchors"], values["previously_empty"]
        return values


def _task_key(group_id: str) -> str:
    return TASK_PREFIX + group_id


class SnowLumaRecovery:
    def __init__(self, db: Database, client: NapCatClient, collector: MessageCollector,
                 *, serve_summaries: bool) -> None:
        self.db = db
        self.client = client
        self.collector = collector
        self.serve_summaries = serve_summaries
        self.status: dict[str, Any] = {
            "state": "idle", "groups": 0, "stored": 0,
            "pending": 0, "errors": 0, "last_run_at": None,
        }

    def _groups_and_tasks(self) -> tuple[list[Group], dict[str, RecoveryTask]]:
        with self.db.session() as session:
            groups = groups_repo.list_groups(session, enabled_only=True)
            keys = [_task_key(group.group_id) for group in groups]
            tasks = {
                row.key[len(TASK_PREFIX):]: RecoveryTask(**row.value)
                for row in session.scalars(select(SystemConfig).where(SystemConfig.key.in_(keys)))
            }
        return groups, tasks

    def tasks(self) -> list[dict[str, Any]]:
        groups, records = self._groups_and_tasks()
        return [
            {"group_id": group.group_id, "group_name": group.group_name, **records[group.group_id].public()}
            for group in groups if group.group_id in records
        ]

    def _save(self, group_id: str, task: RecoveryTask) -> None:
        task.updated_at = now_utc().isoformat()
        with self.db.session() as session:
            system_repo.set_config(session, _task_key(group_id), asdict(task))
            if task.state == "complete":
                group = groups_repo.get_group_by_qq(session, group_id)
                through = datetime.fromisoformat(task.through_at)
                if (group is not None and group.enabled
                        and (group.backfill_cursor_at is None or group.backfill_cursor_at < through)):
                    group.backfill_cursor_at = through

    def _retry(self, group_id: str, task: RecoveryTask, error: str, *, restart_page: bool = False) -> None:
        task.state = "retry"
        task.retries += 1
        task.error = error
        task.retry_at = (now_utc() + timedelta(seconds=min(600, 30 * 2 ** min(task.retries - 1, 5)))).isoformat()
        if restart_page:
            task.anchor = task.anchor_at = None
            task.recent_anchors.clear()
        self._save(group_id, task)

    def _result(self, stats: BackfillStats) -> BackfillStats:
        state = (
            "waiting" if stats.waiting else "pending" if stats.pending
            else "partial" if stats.errors else "complete"
        )
        self.status = {"state": state, **asdict(stats), "last_run_at": now_utc().isoformat()}
        return stats

    async def run_once(self, *, lookback_hours: int, continuation_only: bool = False) -> BackfillStats:
        self.status = {**self.status, "state": "running"}
        groups, records = self._groups_and_tasks()
        stats = BackfillStats(groups=len(groups))
        if not groups:
            return self._result(stats)
        try:
            health = await self.client.get_status()
            if health.get("online") is not True:
                stats.waiting = True
                return self._result(stats)
            self_id = str((await self.client.get_login_info()).get("user_id") or "")
            if not self_id:
                stats.waiting = True
                return self._result(stats)
        except NapCatError:
            stats.waiting = True
            return self._result(stats)

        run_at = now_utc().replace(microsecond=0)
        first_allowed = run_at - timedelta(hours=max(1, lookback_hours))
        for group in groups:
            task = records.get(group.group_id)
            if task is None or task.state == "complete":
                if continuation_only:
                    continue
                enrolled = min(group.created_at, group.last_seen_message_at or group.created_at)
                start = group.backfill_cursor_at or max(enrolled, first_allowed)
                start = start.replace(microsecond=0)
                if start >= run_at:
                    continue
                task = RecoveryTask(
                    from_at=start.isoformat(), through_at=run_at.isoformat(),
                    previously_empty=(task is not None and task.oldest_at is None
                                      and task.through_at == start.isoformat()),
                )
                self._save(group.group_id, task)
            if task.retry_at and datetime.fromisoformat(task.retry_at) > run_at:
                stats.errors += 1
                continue
            if task.anchor is None and run_at > datetime.fromisoformat(task.through_at):
                task.through_at = run_at.isoformat()
                self._save(group.group_id, task)
            before = task.stored
            try:
                await self._scan(group, task, self_id)
            except (NapCatError, TimeoutError, ValueError) as error:
                logger.warning("SnowLuma 历史补采暂缓，错误类型 %s", type(error).__name__)
                self._retry(
                    group.group_id, task, "历史接口暂不可用，任务将重试",
                    restart_page=task.anchor is not None and task.retries >= 1,
                )
            stats.stored += task.stored - before
            if task.state == "retry":
                stats.errors += 1
            elif task.state == "pending":
                stats.pending += 1
        return self._result(stats)

    async def _scan(self, group: Group, task: RecoveryTask, self_id: str) -> None:
        start = datetime.fromisoformat(task.from_at)
        end = datetime.fromisoformat(task.through_at)
        seen_anchors = set(task.recent_anchors)
        if task.anchor is not None:
            seen_anchors.add(str(task.anchor))
        for _ in range(PAGES_PER_PASS):
            messages = await asyncio.wait_for(
                self.client.get_group_msg_history(group.group_id, message_id=task.anchor, count=PAGE_SIZE),
                timeout=PAGE_TIMEOUT,
            )
            if not messages:
                if ((task.anchor is None and task.oldest_at is None and group.last_seen_message_at is None)
                        or (task.anchor is not None and task.previously_empty)
                        or (task.anchor_at and datetime.fromisoformat(task.anchor_at) <= start)):
                    self._complete(group.group_id, task)
                else:
                    self._retry(group.group_id, task, "接口在补采起点前已无可读历史", restart_page=True)
                return

            oldest = min(parse_epoch(event["time"]) for event in messages)
            if task.anchor_at and oldest > datetime.fromisoformat(task.anchor_at):
                self._retry(group.group_id, task, "分页断点已失效，将从最新一页重新定位", restart_page=True)
                return
            selected = [
                {**event, "self_id": event.get("self_id") or self_id}
                for event in messages if start <= parse_epoch(event["time"]) <= end
            ]
            saved = await self.collector.store_recovery_page(group.group_id, selected)
            if saved is None:
                return
            task.stored += saved
            if task.oldest_at is None or oldest < datetime.fromisoformat(task.oldest_at):
                task.oldest_at = oldest.isoformat()
            if oldest < start:
                self._complete(group.group_id, task)
                return

            anchor = next((
                event["message_id"] for event in messages
                if parse_epoch(event["time"]) == oldest and str(event["message_id"]) not in seen_anchors
            ), None)
            if anchor is None:
                self._retry(group.group_id, task, "历史分页重复，任务将重新定位", restart_page=True)
                return
            seen_anchors.add(str(anchor))
            task.anchor, task.anchor_at = anchor, oldest.isoformat()
            task.recent_anchors = [*task.recent_anchors[-31:], str(anchor)]
            task.state, task.error, task.retry_at = "pending", "", None
            self._save(group.group_id, task)

    def _complete(self, group_id: str, task: RecoveryTask) -> None:
        task.state, task.error, task.retry_at = "complete", "", None
        task.anchor = task.anchor_at = None
        task.recent_anchors.clear()
        self._save(group_id, task)
        if self.serve_summaries and task.stored:
            with self.db.session() as session:
                summaries_repo.requeue_empty_tasks_with_messages(session, group_id)
