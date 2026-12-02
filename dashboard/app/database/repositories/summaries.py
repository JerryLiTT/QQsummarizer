from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Integer, cast, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.database.models import Group, Message, Summary, SummaryChunk, SummaryTask, SystemConfig

_READ_BASELINE = "_summary_read_baseline"


def seed_read_baseline(session: Session) -> None:
    if session.get(SystemConfig, _READ_BASELINE) is None:
        baseline = session.scalar(select(func.max(Summary.id))) or 0
        session.execute(insert(SystemConfig).values(
            key=_READ_BASELINE, value=baseline, description="摘要未读功能启用时的归档位置",
        ).on_conflict_do_nothing(index_elements=[SystemConfig.key]))


def unread_groups(session: Session, user_id: int) -> set[str]:
    baseline = session.get(SystemConfig, _READ_BASELINE)
    after = baseline.value if baseline else 0
    prefix = f"_summary_read:{user_id}:"
    read = {key[len(prefix):]: value for key, value in session.execute(
        select(SystemConfig.key, SystemConfig.value).where(SystemConfig.key.startswith(prefix, autoescape=True))
    )}
    return {
        group_id for group_id, latest_id in session.execute(
            select(Summary.group_id, func.max(Summary.id)).where(Summary.id > after).group_by(Summary.group_id)
        )
        if latest_id > read.get(group_id, after)
    }


def mark_read(session: Session, user_id: int, summary: Summary) -> None:
    statement = insert(SystemConfig).values(
        key=f"_summary_read:{user_id}:{summary.group_id}", value=summary.id,
        description="摘要阅读进度",
    )
    session.execute(statement.on_conflict_do_update(
        index_elements=[SystemConfig.key],
        set_={"value": statement.excluded.value, "updated_at": now_utc()},
        where=cast(SystemConfig.value, Integer) < summary.id,
    ))


def requeue_empty_tasks_with_messages(session: Session, group_id: str) -> int:
    """Requeue periods that were marked empty before messages were backfilled."""
    tasks = list(
        session.scalars(
            select(SummaryTask).where(
                SummaryTask.group_id == group_id,
                SummaryTask.status == "empty",
                SummaryTask.cloud_job_id.is_(None),
            )
        )
    )
    requeued = 0
    for task in tasks:
        has_message = session.scalar(
            select(Message.id)
            .where(
                Message.group_id == group_id,
                Message.message_time >= task.period_start,
                Message.message_time < task.period_end,
            )
            .limit(1)
        )
        if has_message is None:
            continue
        task.status = "queued"
        task.error = ""
        task.finished_at = None
        task.attempt_count = 0
        requeued += 1
    return requeued


def create_auto_task(
    session: Session,
    *,
    group: Group,
    period_start: datetime,
    period_end: datetime,
    max_retries: int,
) -> tuple[SummaryTask, bool]:
    existing = session.scalar(
        select(SummaryTask).where(
            SummaryTask.group_id == group.group_id,
            SummaryTask.period_start == period_start,
            SummaryTask.period_end == period_end,
            SummaryTask.is_auto.is_(True),
        )
    )
    if existing is not None:
        return existing, False
    task = SummaryTask(
        group_id=group.group_id,
        period_start=period_start,
        period_end=period_end,
        status="queued",
        priority=group.priority,
        max_retries=max_retries,
        is_auto=True,
        requested_by="scheduler",
    )
    session.add(task)
    session.flush()
    return task, True


def create_manual_task(
    session: Session,
    *,
    group: Group,
    period_start: datetime,
    period_end: datetime,
    prompt_version_id: int | None,
    requested_by: str,
    max_retries: int,
) -> SummaryTask:
    task = SummaryTask(
        group_id=group.group_id,
        period_start=period_start,
        period_end=period_end,
        status="queued",
        priority=group.priority,
        max_retries=max_retries,
        is_auto=False,
        prompt_version_id=prompt_version_id,
        requested_by=requested_by,
    )
    session.add(task)
    session.flush()
    return task


def get_task(session: Session, task_id: int) -> SummaryTask | None:
    return session.get(SummaryTask, task_id)


def claim_next_task(session: Session) -> SummaryTask | None:
    row = session.execute(
        select(SummaryTask, Group.group_name)
        .join(Group, Group.group_id == SummaryTask.group_id, isouter=True)
        .where(SummaryTask.status == "queued", SummaryTask.cloud_job_id.is_(None))
        .order_by(
            SummaryTask.priority.desc(),
            Group.group_name,
            SummaryTask.period_start,
            SummaryTask.id,
        )
        .limit(1)
    ).first()
    if row is None:
        return None
    task = row[0]
    task.status = "running"
    task.started_at = now_utc()
    task.attempt_count += 1
    session.flush()
    return task


def requeue_task(session: Session, task: SummaryTask, error: str) -> None:
    task.status = "queued"
    task.error = error[:4000]


def finish_task(
    session: Session, task: SummaryTask, status: str, *, error: str = ""
) -> None:
    task.status = status
    task.error = error[:4000]
    task.finished_at = now_utc()


def task_chunks(session: Session, task_id: int) -> list[SummaryChunk]:
    return list(
        session.scalars(
            select(SummaryChunk)
            .where(SummaryChunk.summary_task_id == task_id)
            .order_by(SummaryChunk.chunk_index)
        )
    )


def create_chunks(
    session: Session, task: SummaryTask, chunks: list[dict[str, Any]]
) -> list[SummaryChunk]:
    existing = task_chunks(session, task.id)
    if existing:
        return existing
    rows: list[SummaryChunk] = []
    for item in chunks:
        chunk = SummaryChunk(
            summary_task_id=task.id,
            chunk_index=item["chunk_index"],
            message_start_id=item.get("message_start_id"),
            message_end_id=item.get("message_end_id"),
            message_count=item["message_count"],
            status="pending",
        )
        session.add(chunk)
        rows.append(chunk)
    session.flush()
    return rows


def next_version(
    session: Session, group_id: str, period_start: datetime, period_end: datetime
) -> int:
    current = session.scalar(
        select(func.max(Summary.version)).where(
            Summary.group_id == group_id,
            Summary.period_start == period_start,
            Summary.period_end == period_end,
        )
    )
    return int(current or 0) + 1


def create_summary(session: Session, **values: Any) -> Summary:
    summary = Summary(**values)
    session.add(summary)
    session.flush()
    return summary


def get_summary(session: Session, summary_id: int) -> Summary | None:
    return session.get(Summary, summary_id)


def latest_summary_for_period(
    session: Session,
    group_id: str,
    period_start: datetime,
    period_end: datetime,
) -> Summary | None:
    return session.scalar(
        select(Summary)
        .where(
            Summary.group_id == group_id,
            Summary.period_start == period_start,
            Summary.period_end == period_end,
        )
        .order_by(Summary.version.desc(), Summary.id.desc())
        .limit(1)
    )


def latest_summary_before(
    session: Session, group_id: str, before: datetime
) -> Summary | None:
    return session.scalar(
        select(Summary)
        .where(Summary.group_id == group_id, Summary.period_end <= before)
        .order_by(Summary.period_end.desc(), Summary.version.desc(), Summary.id.desc())
        .limit(1)
    )


def _summary_filters(
    group_id: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    keyword: str | None = None,
):
    conditions = []
    if group_id:
        conditions.append(Summary.group_id == group_id)
    if start:
        conditions.append(Summary.period_start >= start)
    if end:
        conditions.append(Summary.period_start < end)
    if keyword:
        conditions.append(
            or_(
                Summary.short_summary.contains(keyword),
                Summary.long_summary.contains(keyword),
            )
        )
    return conditions


_RECENT_SUMMARIES = (Summary.created_at.desc(), Summary.version.desc(), Summary.id.desc())


def list_summaries(
    session: Session,
    *,
    group_id: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    keyword: str | None = None,
    limit: int = 50,
    offset: int = 0,
    newest_first: bool = False,
) -> tuple[list[Summary], int]:
    conditions = _summary_filters(group_id, start, end, keyword)
    order = _RECENT_SUMMARIES if newest_first else (
        Summary.period_start.desc(), Summary.version.desc(), Summary.id.desc()
    )
    total = int(
        session.scalar(select(func.count()).select_from(Summary).where(*conditions)) or 0
    )
    rows = list(
        session.scalars(
            select(Summary)
            .where(*conditions)
            .order_by(*order)
            .limit(limit)
            .offset(offset)
        )
    )
    return rows, total


def latest_by_group(
    session: Session,
    *,
    group_id: str | None,
    start: datetime | None,
    end: datetime | None,
    keyword: str | None,
) -> dict:
    ranked = (
        select(
            Summary.id, Summary.group_id, Summary.created_at, Summary.period_end,
            Summary.source_message_count, Summary.cloud_job_id,
            func.row_number().over(partition_by=Summary.group_id, order_by=_RECENT_SUMMARIES).label("rank"),
        )
        .where(*_summary_filters(group_id, start, end, keyword))
        .subquery()
    )
    rows = session.execute(select(ranked).where(ranked.c.rank == 1)).mappings()
    return {row["group_id"]: row for row in rows}


def summary_exists(session: Session, summary_id: int) -> bool:
    return session.get(Summary, summary_id) is not None


def delete_summary(session: Session, summary: Summary) -> None:
    session.delete(summary)


def list_tasks(
    session: Session,
    *,
    status: str | None = None,
    group_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[SummaryTask], int]:
    conditions = []
    if status:
        conditions.append(SummaryTask.status == status)
    if group_id:
        conditions.append(SummaryTask.group_id == group_id)
    total = int(
        session.scalar(select(func.count()).select_from(SummaryTask).where(*conditions))
        or 0
    )
    rows = list(
        session.scalars(
            select(SummaryTask)
            .where(*conditions)
            .order_by(SummaryTask.created_at.desc(), SummaryTask.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return rows, total


def count_tasks_by_status(session: Session) -> dict[str, int]:
    rows = session.execute(
        select(SummaryTask.status, func.count()).group_by(SummaryTask.status)
    )
    return {str(status): int(count) for status, count in rows}


def latest_auto_task_period(session: Session, group_id: str) -> SummaryTask | None:
    return session.scalar(
        select(SummaryTask)
        .where(SummaryTask.group_id == group_id, SummaryTask.is_auto.is_(True))
        .order_by(SummaryTask.period_end.desc())
        .limit(1)
    )


def auto_task_for_period(
    session: Session, group_id: str, period_start: datetime, period_end: datetime
) -> SummaryTask | None:
    return session.scalar(
        select(SummaryTask)
        .where(
            SummaryTask.group_id == group_id,
            SummaryTask.period_start == period_start,
            SummaryTask.period_end == period_end,
            SummaryTask.is_auto.is_(True),
        )
        .order_by(SummaryTask.id.desc())
        .limit(1)
    )


def tasks_within(
    session: Session, group_id: str, start: datetime, end: datetime
) -> list[SummaryTask]:
    return list(
        session.scalars(
            select(SummaryTask)
            .where(
                SummaryTask.group_id == group_id,
                SummaryTask.period_start >= start,
                SummaryTask.period_end <= end,
            )
            .order_by(SummaryTask.period_start, SummaryTask.id)
        )
    )


def summaries_within(
    session: Session,
    group_id: str,
    start: datetime,
    end: datetime,
    *,
    include_cloud_archive: bool = True,
) -> list[Summary]:
    """Latest version for every period fully inside ``[start, end)``."""
    stmt = (
        select(Summary)
        .where(
            Summary.group_id == group_id,
            Summary.period_start >= start,
            Summary.period_end <= end,
        )
        .order_by(Summary.period_start, Summary.version.desc(), Summary.id.desc())
    )
    if not include_cloud_archive:
        stmt = stmt.where(Summary.cloud_archive_only.is_(False))
    latest: dict[tuple[datetime, datetime], Summary] = {}
    for summary in session.scalars(stmt):
        latest.setdefault((summary.period_start, summary.period_end), summary)
    return sorted(latest.values(), key=lambda item: (item.period_start, item.id))
