from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.timezone import now_utc
from app.database.models import Group, SummaryTask
from app.database.repositories import summaries as summary_repo
from tests.support import add_summary_task, beijing, create_group

START = beijing(2026, 10, 3, 10, 0)
END = beijing(2026, 10, 3, 11, 0)


def test_auto_task_dedupe_but_manual_tasks_are_separate(db):
    create_group(db)
    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "10001"))
        first, created = summary_repo.create_auto_task(
            session, group=group, period_start=START, period_end=END, max_retries=2
        )
        again, created_again = summary_repo.create_auto_task(
            session, group=group, period_start=START, period_end=END, max_retries=2
        )
        manual_a = summary_repo.create_manual_task(
            session,
            group=group,
            period_start=START,
            period_end=END,
            prompt_version_id=None,
            requested_by="admin",
            max_retries=2,
        )
        manual_b = summary_repo.create_manual_task(
            session,
            group=group,
            period_start=START,
            period_end=END,
            prompt_version_id=None,
            requested_by="admin",
            max_retries=2,
        )
    assert created is True
    assert created_again is False
    assert first.id == again.id
    assert manual_a.id != manual_b.id
    assert manual_a.is_auto is False


def test_database_enforces_one_auto_task_per_period(db):
    create_group(db)
    add_summary_task(db, "10001", START, END, is_auto=True)
    with pytest.raises(IntegrityError):
        with db.session() as session:
            session.add(
                SummaryTask(
                    group_id="10001",
                    period_start=START,
                    period_end=END,
                    status="queued",
                    is_auto=True,
                )
            )
    with db.session() as session:
        assert len(list(session.scalars(select(SummaryTask)))) == 1


def test_claim_order_priority_then_group_then_period(db):
    create_group(db, "10001", "Group A", priority=100)
    create_group(db, "10002", "Group B", priority=200)
    create_group(db, "10003", "Group C", priority=200)
    add_summary_task(db, "10001", START, END, priority=100)
    add_summary_task(db, "10002", START, END, priority=200)
    add_summary_task(db, "10003", START, END, priority=200)
    add_summary_task(
        db,
        "10003",
        beijing(2026, 10, 3, 9, 0),
        beijing(2026, 10, 3, 10, 0),
        priority=200,
    )

    with db.session() as session:
        first = summary_repo.claim_next_task(session)
        assert first is not None
        assert first.group_id == "10002"  # same priority, Group B sorts first
        assert first.status == "running"
        assert first.attempt_count == 1
        assert first.started_at is not None

        second = summary_repo.claim_next_task(session)
        assert second is not None
        assert second.group_id == "10003"
        assert second.period_start == beijing(2026, 10, 3, 9, 0)
        assert second.status == "running"

        third = summary_repo.claim_next_task(session)
        assert third is not None
        assert third.group_id == "10003"
        assert third.period_start == START

        fourth = summary_repo.claim_next_task(session)
        assert fourth is not None
        assert fourth.group_id == "10001"

        assert summary_repo.claim_next_task(session) is None


def test_claim_only_returns_queued_tasks(db):
    create_group(db)
    add_summary_task(db, "10001", START, END, status="success")
    add_summary_task(db, "10001", START, END, status="failed", is_auto=False)
    add_summary_task(db, "10001", START, END, status="empty", is_auto=False)
    with db.session() as session:
        assert summary_repo.claim_next_task(session) is None


def test_finish_task_records_terminal_state(db):
    create_group(db)
    task_id = add_summary_task(db, "10001", START, END)
    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        summary_repo.finish_task(session, task, "failed", error="模型失败")
        assert task.status == "failed"
        assert task.error == "模型失败"
        assert task.finished_at is not None
        assert task.finished_at <= now_utc()
