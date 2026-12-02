from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.cloud_client import CloudClient, CloudError
from app.core.timezone import now_utc
from app.database.database import Database
from app.database.models import Group, Summary, SummaryTask
from app.database.repositories import summaries as summary_repo
from app.database.repositories import system as system_repo
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

_STATE_KEY = "_cloud_summary_sync"
_DEFAULT_RULE = {"enabled": True, "interval_minutes": 60, "focus": [], "instructions": ""}
_TERMINAL = {"sent", "archived", "empty", "cancelled", "send_uncertain"}
_REFRESH_BATCH = 12

CLOUD_JOB_STATES = {
    "pending_fetch": ("queued", "等待拉取"),
    "fetching": ("running", "拉取消息"),
    "fetch_retry": ("retrying", "等待重试拉取"),
    "fetch_blocked": ("failed", "拉取受阻"),
    "history_gap": ("failed", "历史消息缺口"),
    "ready": ("queued", "等待生成"),
    "generating": ("running", "正在生成"),
    "ai_retry": ("retrying", "等待重试生成"),
    "ai_blocked": ("failed", "生成受阻"),
    "pending_send": ("queued", "等待云端投递"),
    "sending": ("running", "云端投递中"),
    "send_retry": ("retrying", "等待重试投递"),
    "send_blocked": ("failed", "云端投递受阻"),
    "send_uncertain": ("failed", "云端投递结果待核对"),
    "sent": ("success", "云端已投递"),
    "archived": ("success", "已归档"),
    "empty": ("empty", "无消息"),
    "cancelled": ("cancelled", "已取消"),
}
CLOUD_RETRY_STATES = {
    "fetch_retry", "fetch_blocked", "history_gap", "ai_retry", "ai_blocked",
    "send_retry", "send_blocked",
}
CLOUD_CANCEL_STATES = {"pending_fetch", "ready", "pending_send"} | CLOUD_RETRY_STATES

AfterSummary = Callable[[int], Awaitable[None]]


def _effective_rule(defaults: dict, override: dict) -> dict:
    values = {**_DEFAULT_RULE, **defaults, **override}
    period = int(values["interval_minutes"])
    if period < 1 or period > 525_600:
        raise ValueError("invalid summary period")
    return {
        "enabled": bool(values["enabled"]),
        "interval_minutes": period,
        "focus": list(values["focus"]),
        "instructions": str(values["instructions"] or ""),
    }


def _timestamp(value: int | float) -> datetime:
    return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)


def _cache_group(
    session: Session,
    group_id: str,
    title: str | None,
    rule: dict,
    *,
    collect: bool,
) -> None:
    group = session.scalar(select(Group).where(Group.group_id == group_id))
    if group is None:
        session.execute(
            insert(Group)
            .values(
                group_id=group_id,
                group_name=title or group_id,
                enabled=collect,
                summary_enabled=rule["enabled"],
                summary_period_minutes=rule["interval_minutes"],
                qq_send_enabled=False,
                allow_email=False,
                cloud_rule_json=rule,
            )
            .on_conflict_do_nothing(index_elements=[Group.group_id])
        )
        group = session.scalar(select(Group).where(Group.group_id == group_id))
    if title:
        group.group_name = title
    group.summary_enabled = rule["enabled"]
    group.summary_period_minutes = rule["interval_minutes"]
    group.cloud_rule_json = rule


class CloudSync:
    """Mirror the worker's rules, queue and archive into the desktop database."""

    def __init__(
        self, db: Database, client: CloudClient, *, after_summary: AfterSummary | None = None
    ) -> None:
        self._db = db
        self._client = client
        self._after_summary = after_summary
        self._lock = asyncio.Lock()
        self._refresh_after_id = 0
        self._mutated_jobs: set[int] = set()

    def set_after_summary(self, callback: AfterSummary) -> None:
        self._after_summary = callback

    @staticmethod
    def status(session: Session) -> dict:
        return system_repo.get_config(session, _STATE_KEY) or {}

    async def sync(self) -> None:
        async with self._lock:
            with self._db.session() as session:
                state = self.status(session)
            previous_id = state.get("latest_id")
            head = await asyncio.to_thread(self._client.snapshot)
            head["jobs"] = await self._with_previous_results(head["jobs"])
            latest_id = max((job["id"] for job in head["jobs"]), default=0)
            seen = self._apply_snapshot(head, allow_delivery=previous_id is not None)
            cursor = head["next_before_id"]
            while cursor is not None and (previous_id is None or cursor > previous_id):
                page = await asyncio.to_thread(self._client.snapshot, before_id=cursor)
                jobs = await self._with_previous_results(page["jobs"])
                seen.update(self._apply_jobs_page(jobs, allow_delivery=previous_id is not None))
                new_cursor = page["next_before_id"]
                if new_cursor is not None and new_cursor >= cursor:
                    raise CloudError("云端归档分页未能继续")
                cursor = new_cursor
            await self._refresh_older(seen, allow_delivery=previous_id is not None)
            with self._db.session() as session:
                state = self.status(session)
                state["latest_id"] = max(latest_id, previous_id or 0)
                state["last_sync_at"] = now_utc().isoformat()
                system_repo.set_config(session, _STATE_KEY, state)
            await self._deliver_pending()

    async def set_rule(self, group_id: str, rule: dict) -> dict:
        async with self._lock:
            response = await asyncio.to_thread(self._client.set_rule, group_id, rule)
            if not response.get("ok"):
                raise CloudError("云端未保存群规则")
            with self._db.session() as session:
                state = self.status(session)
                effective = _effective_rule(state.get("defaults", {}), response["rule"])
                _cache_group(session, group_id, None, effective, collect=False)
            return response

    async def job_action(self, action: str, **fields: Any) -> dict:
        async with self._lock:
            response = await asyncio.to_thread(self._client.job_action, action, **fields)
            if not response.get("ok"):
                raise CloudError("云端未接受任务操作")
            if row := response.get("job"):
                jobs = await self._with_previous_results([row])
                self._apply_jobs_page(jobs, allow_delivery=False)
            elif job_id := response.get("job_id") or fields.get("job_id"):
                self._mutated_jobs.add(job_id)
                try:
                    await self._refresh_mutation(job_id)
                except CloudError:
                    logger.warning("云端任务 #%s 的操作已提交，将在下次同步时更新状态", job_id)
            return response

    async def _refresh_mutation(self, job_id: int) -> None:
        page = await asyncio.to_thread(self._client.snapshot, job_id=job_id)
        jobs = await self._with_previous_results(page["jobs"])
        if self._apply_jobs_page(jobs, allow_delivery=False):
            self._mutated_jobs.discard(job_id)

    async def _with_previous_results(self, jobs: list[dict]) -> list[dict]:
        candidates = {row["id"] for row in jobs if row.get("revision", 1) > 1}
        if not candidates:
            return jobs
        with self._db.session() as session:
            known = dict(session.execute(
                select(Summary.cloud_job_id, func.max(Summary.cloud_revision))
                .where(Summary.cloud_job_id.in_(candidates))
                .group_by(Summary.cloud_job_id)
            ).all())
        enriched = []
        for row in jobs:
            job_id = row["id"]
            previous_revision = known.get(job_id, 0)
            if job_id in candidates and row["revision"] > previous_revision + 1:
                if "previous_results" not in row:
                    page = await asyncio.to_thread(self._client.snapshot, job_id=job_id)
                    row = next((item for item in page["jobs"] if item["id"] == job_id), row)
                history = list(row.get("previous_results") or [])
                cursor = row.get("next_before_revision")
                while cursor is not None and cursor > previous_revision + 1:
                    page = await asyncio.to_thread(
                        self._client.snapshot, job_id=job_id, before_revision=cursor
                    )
                    older = next((item for item in page["jobs"] if item["id"] == job_id), None)
                    if older is None:
                        raise CloudError("云端任务历史版本暂不可用")
                    history.extend(older.get("previous_results") or [])
                    new_cursor = older.get("next_before_revision")
                    if new_cursor is not None and new_cursor >= cursor:
                        raise CloudError("云端任务历史版本分页未能继续")
                    cursor = new_cursor
                row = {**row, "previous_results": history}
            enriched.append(row)
        return enriched

    async def _refresh_older(self, seen: set[int], *, allow_delivery: bool) -> None:
        for job_id in sorted(self._mutated_jobs):
            await self._refresh_mutation(job_id)
            seen.add(job_id)
        with self._db.session() as session:
            open_ids = list(
                session.scalars(
                    select(SummaryTask.cloud_job_id)
                    .where(SummaryTask.cloud_state.notin_(_TERMINAL))
                    .order_by(SummaryTask.cloud_job_id)
                )
            )
        older = [job_id for job_id in open_ids if job_id not in seen]
        later = [job_id for job_id in older if job_id > self._refresh_after_id]
        earlier = [job_id for job_id in older if job_id <= self._refresh_after_id]
        for job_id in (later + earlier)[:_REFRESH_BATCH]:
            page = await asyncio.to_thread(self._client.snapshot, job_id=job_id)
            jobs = await self._with_previous_results(page["jobs"])
            self._apply_jobs_page(jobs, allow_delivery=allow_delivery)
            self._refresh_after_id = job_id

    def _apply_snapshot(self, value: dict, *, allow_delivery: bool) -> set[int]:
        with self._db.session() as session:
            try:
                defaults, overrides = value["defaults"], value["overrides"]
                group_titles = {str(row["group_id"]): row["title"] for row in value["groups"]}
                group_ids = group_titles.keys() | overrides.keys()
                for group_id in group_ids:
                    rule = _effective_rule(defaults, overrides.get(group_id, {}))
                    _cache_group(
                        session, group_id, group_titles.get(group_id), rule,
                        collect=group_id in group_titles,
                    )
                state = self.status(session)
                state.update(defaults=defaults, enabled=value["enabled"], model=value["model"])
                system_repo.set_config(session, _STATE_KEY, state)
                return self._apply_jobs(session, value["jobs"], defaults, allow_delivery)
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise CloudError("云端返回的群或任务数据格式不受支持") from exc

    def _apply_jobs_page(self, jobs: list[dict], *, allow_delivery: bool) -> set[int]:
        if not jobs:
            return set()
        with self._db.session() as session:
            state = self.status(session)
            try:
                return self._apply_jobs(session, jobs, state.get("defaults", {}), allow_delivery)
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise CloudError("云端返回的任务数据格式不受支持") from exc

    def _apply_jobs(
        self, session: Session, jobs: list[dict], defaults: dict, allow_delivery: bool
    ) -> set[int]:
        if not jobs:
            return set()
        ids = {row["id"] for row in jobs}
        group_ids = {str(row["group_id"]) for row in jobs}
        existing_groups = set(
            session.scalars(select(Group.group_id).where(Group.group_id.in_(group_ids)))
        )
        for group_id in group_ids - existing_groups:
            _cache_group(session, group_id, None, _effective_rule(defaults, {}), collect=False)
        tasks = {
            task.cloud_job_id: task
            for task in session.scalars(
                select(SummaryTask).where(SummaryTask.cloud_job_id.in_(ids))
            )
        }
        summaries = {
            (summary.cloud_job_id, summary.cloud_revision): summary
            for summary in session.scalars(select(Summary).where(Summary.cloud_job_id.in_(ids)))
        }
        for row in sorted(jobs, key=lambda row: row["id"]):
            job_id = row["id"]
            revision = row.get("revision", 1)
            task = self._save_task(session, tasks.get(job_id), row)
            for previous in sorted(row.get("previous_results") or [], key=lambda item: item["revision"]):
                prior_revision = previous["revision"]
                if prior_revision < revision and (job_id, prior_revision) not in summaries:
                    prior = {**row, **previous, "state": "archived"}
                    self._save_result(session, task, prior, prior_revision, allow_delivery=False)
            saved = summaries.get((job_id, revision))
            if saved is None:
                self._save_result(session, task, row, revision, allow_delivery)
            elif saved.summary_task_id != task.id:
                saved.summary_task_id = task.id
        return ids

    @staticmethod
    def _save_task(session: Session, task: SummaryTask | None, row: dict) -> SummaryTask:
        group_id, start, end = str(row["group_id"]), _timestamp(row["start"]), _timestamp(row["end"])
        if task is None:
            task = SummaryTask(
                group_id=group_id,
                period_start=start,
                period_end=end,
                is_auto=False,
                requested_by="cloud",
                cloud_job_id=row["id"],
                created_at=end,
            )
            session.add(task)
        elif (task.group_id, task.period_start, task.period_end) != (group_id, start, end):
            raise ValueError("cloud job identity changed")
        state = row["state"]
        task.status = CLOUD_JOB_STATES.get(state, (state, ""))[0]
        task.cloud_state = state
        task.cloud_message_count = row["message_count"]
        task.cloud_next_at = _timestamp(row["next_at"]) if row["next_at"] else None
        task.error = row["note"] or ""
        task.attempt_count = row["attempts"]
        task.finished_at = (task.finished_at or end) if state in _TERMINAL else None
        if task.id is None:
            session.flush()
        return task

    def _save_result(
        self, session: Session, task: SummaryTask, row: dict, revision: int, allow_delivery: bool
    ) -> None:
        result = row.get("result") or {}
        rendered = (row.get("rendered") or "").strip()
        short_summary = result.get("short_summary") or rendered
        long_summary = result.get("long_summary") or rendered
        if not (short_summary or long_summary):
            return
        if row["state"] == "empty":
            return
        eligible = (
            allow_delivery
            and self._after_summary is not None
            and revision == 1
            and row.get("is_auto") is True
            and row.get("delivery") == "archive"
            and row["state"] == "archived"
        )
        email_eligible = (
            eligible
            and ConfigService(session).get_bool("email_global_enabled")
            and bool(session.scalar(select(Group.allow_email).where(Group.group_id == task.group_id)))
        )
        version = summary_repo.next_version(
            session, task.group_id, task.period_start, task.period_end
        )
        summary_repo.create_summary(
            session,
            group_id=task.group_id,
            period_start=task.period_start,
            period_end=task.period_end,
            version=version,
            short_summary=short_summary or long_summary,
            long_summary=long_summary or short_summary,
            focus_points_json=result.get("focus_points") or [],
            source_message_count=row["message_count"] or 0,
            summary_task_id=task.id,
            created_at=task.period_end,
            created_by="cloud",
            cloud_job_id=task.cloud_job_id,
            cloud_revision=revision,
            cloud_rendered=rendered or None,
            cloud_archive_only=not email_eligible,
            cloud_delivery_pending=eligible,
        )

    async def _deliver_pending(self) -> None:
        callback = self._after_summary
        if callback is None:
            return
        with self._db.session() as session:
            pending = list(
                session.scalars(
                    select(Summary.id).where(Summary.cloud_delivery_pending.is_(True))
                )
            )
        for summary_id in pending:
            try:
                await callback(summary_id)
            except Exception:
                logger.exception("云端总结 #%s 投递入队失败", summary_id)
                continue
            with self._db.session() as session:
                summary = session.get(Summary, summary_id)
                if summary is not None:
                    summary.cloud_delivery_pending = False
