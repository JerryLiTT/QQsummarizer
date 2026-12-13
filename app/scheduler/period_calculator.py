from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.timezone import Period, window_for, windows_between
from app.database.models import Group
from app.database.repositories import summaries as summary_repo


def _daily_first(group: Group) -> int:
    try:
        value = int(group.daily_first_minutes or 0)
    except (TypeError, ValueError):
        value = 0
    return max(0, min(value, 1439))


def periods_to_enqueue(
    session: Session,
    group: Group,
    now: datetime,
    *,
    backfill_days: int,
) -> list[Period]:
    """Schedule windows that ended since the last task and still need a task.

    Windows follow ``daily_first_minutes`` + ``summary_period_minutes`` per local
    day (see ``app.core.timezone``). The current window is excluded because it has
    not finished yet.
    """
    minutes = max(1, int(group.summary_period_minutes))
    first = _daily_first(group)
    current = window_for(now, minutes, first)
    latest = summary_repo.latest_auto_task_period(session, group.group_id)
    if latest is not None:
        cursor = latest.period_end
    else:
        floor = now - timedelta(days=max(0, backfill_days))
        created = group.created_at or floor
        start = max(created, floor)
        cursor = window_for(start, minutes, first).start
    if cursor >= current.start:
        return []
    return windows_between(cursor, current.start, minutes, first)
