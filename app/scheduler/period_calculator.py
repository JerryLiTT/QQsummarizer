from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.timezone import Period, period_for, periods_between
from app.database.models import Group
from app.database.repositories import summaries as summary_repo


def periods_to_enqueue(
    session: Session,
    group: Group,
    now: datetime,
    *,
    backfill_days: int,
) -> list[Period]:
    """Aligned periods that ended since the last task and still need a task.

    The current period is excluded because it has not finished yet.
    """
    minutes = max(1, int(group.summary_period_minutes))
    current = period_for(now, minutes)
    latest = summary_repo.latest_auto_task_period(session, group.group_id)
    if latest is not None:
        cursor = latest.period_end
    else:
        floor = now - timedelta(days=max(0, backfill_days))
        created = group.created_at or floor
        start = max(created, floor)
        cursor = period_for(start, minutes).start
    if cursor >= current.start:
        return []
    return periods_between(cursor, current.start, minutes)
