from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.timezone import (
    Period,
    format_period_local,
    period_for,
    periods_between,
    previous_period,
)
from app.database.repositories import groups as group_repo
from app.database.repositories import summaries as summary_repo
from app.scheduler.period_calculator import periods_to_enqueue
from tests.support import add_summary_task, beijing, create_group, utc


def test_60_minute_period_is_aligned_to_beijing_hour():
    moment = beijing(2026, 10, 3, 16, 30)
    period = period_for(moment, 60)
    assert period.start == beijing(2026, 10, 3, 16, 0)
    assert period.end == beijing(2026, 10, 3, 17, 0)


def test_period_boundary_belongs_to_next_period():
    boundary = beijing(2026, 10, 3, 17, 0)
    period = period_for(boundary, 60)
    assert period.start == beijing(2026, 10, 3, 17, 0)
    assert period.end == beijing(2026, 10, 3, 18, 0)


def test_45_minute_period_is_anchored_at_local_midnight():
    moment = beijing(2026, 10, 3, 16, 50)
    period = period_for(moment, 45)
    assert period.start == beijing(2026, 10, 3, 16, 30)
    assert period.end == beijing(2026, 10, 3, 17, 15)


def test_period_crossing_local_midnight():
    moment = beijing(2026, 10, 3, 23, 40)
    period = period_for(moment, 45)
    assert period.start == beijing(2026, 10, 3, 23, 15)
    assert period.end == beijing(2026, 10, 4, 0, 0)
    assert format_period_local(period) == "2026-10-03 23:15-23:59"


def test_period_uses_beijing_time_not_utc():
    # 2026-10-03 16:30 UTC == 2026-10-04 00:30 Beijing.
    period = period_for(utc(2026, 10, 3, 16, 30), 60)
    assert period.start == beijing(2026, 10, 4, 0, 0)
    assert period.end == beijing(2026, 10, 4, 1, 0)


def test_previous_period_handles_midnight():
    period = period_for(beijing(2026, 10, 4, 0, 10), 60)
    previous = previous_period(period, 60)
    assert previous.start == beijing(2026, 10, 3, 23, 0)
    assert previous.end == beijing(2026, 10, 4, 0, 0)


def test_periods_between_only_returns_fully_contained_periods():
    start = beijing(2026, 10, 3, 14, 30)
    end = beijing(2026, 10, 3, 17, 0)
    periods = periods_between(start, end, 60)
    assert periods == [
        Period(beijing(2026, 10, 3, 15, 0), beijing(2026, 10, 3, 16, 0)),
        Period(beijing(2026, 10, 3, 16, 0), beijing(2026, 10, 3, 17, 0)),
    ]


def test_periods_between_returns_empty_for_inverted_range():
    assert periods_between(beijing(2026, 10, 3, 16, 0), beijing(2026, 10, 3, 15, 0), 60) == []


def test_invalid_period_minutes_rejected():
    with pytest.raises(ValueError):
        period_for(beijing(2026, 10, 3, 16, 0), 0)


def test_periods_to_enqueue_excludes_current_period(db):
    now = beijing(2026, 10, 3, 16, 0)
    group_id = create_group(db, created_at=now - timedelta(hours=2))
    with db.session() as session:
        group = group_repo.get_group_by_qq(session, group_id)
        periods = periods_to_enqueue(session, group, now, backfill_days=7)

    assert periods == [
        Period(beijing(2026, 10, 3, 14, 0), beijing(2026, 10, 3, 15, 0)),
        Period(beijing(2026, 10, 3, 15, 0), beijing(2026, 10, 3, 16, 0)),
    ]


def test_periods_to_enqueue_resumes_after_latest_auto_task(db):
    now = beijing(2026, 10, 3, 16, 0)
    group_id = create_group(db, created_at=now - timedelta(hours=3))
    add_summary_task(
        db,
        group_id,
        beijing(2026, 10, 3, 14, 0),
        beijing(2026, 10, 3, 15, 0),
        status="success",
    )
    with db.session() as session:
        group = group_repo.get_group_by_qq(session, group_id)
        periods = periods_to_enqueue(session, group, now, backfill_days=7)

    assert periods == [
        Period(beijing(2026, 10, 3, 15, 0), beijing(2026, 10, 3, 16, 0))
    ]


def test_periods_to_enqueue_deduplicates_finished_period(db):
    now = beijing(2026, 10, 3, 16, 0)
    group_id = create_group(db, created_at=now - timedelta(hours=2))
    start = beijing(2026, 10, 3, 15, 0)
    end = beijing(2026, 10, 3, 16, 0)
    with db.session() as session:
        group = group_repo.get_group_by_qq(session, group_id)
        task, created = summary_repo.create_auto_task(
            session, group=group, period_start=start, period_end=end, max_retries=2
        )
        assert created is True
        same, created_again = summary_repo.create_auto_task(
            session, group=group, period_start=start, period_end=end, max_retries=2
        )
        assert created_again is False
        assert same.id == task.id
