from __future__ import annotations

import logging
from datetime import datetime

from app.core.timezone import now_utc
from app.database.database import Database
from app.database.repositories import groups as group_repo
from app.database.repositories import summaries as summary_repo
from app.scheduler.period_calculator import periods_to_enqueue
from app.scheduler.priority import group_sort_key
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)


def enqueue_due_tasks(db: Database, now: datetime | None = None) -> int:
    """Create persistent auto tasks for every finished, unconsumed period."""
    current = now or now_utc()
    created = 0
    with db.session() as session:
        config = ConfigService(session)
        if not config.get_bool("scheduler_enabled"):
            return 0
        backfill_days = config.get_int("summary_backfill_days")
        max_retries = config.get_int("summary_max_retries")
        groups = [
            group
            for group in group_repo.list_groups(session, enabled_only=True)
            if group.summary_enabled
        ]
        groups.sort(key=group_sort_key)
        for group in groups:
            for period in periods_to_enqueue(
                session, group, current, backfill_days=backfill_days
            ):
                _task, was_created = summary_repo.create_auto_task(
                    session,
                    group=group,
                    period_start=period.start,
                    period_end=period.end,
                    max_retries=max_retries,
                )
                if was_created:
                    created += 1
    if created:
        logger.info("新建 %s 个周期总结任务", created)
    return created
