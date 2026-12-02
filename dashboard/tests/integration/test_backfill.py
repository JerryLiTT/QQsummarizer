from __future__ import annotations

from datetime import timedelta, timezone
from typing import Any

from sqlalchemy import func, select

from app.core.timezone import now_utc
from app.database.models import Group, MediaFile, Message, SummaryTask
from app.messages.backfill import MessageBackfill
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatError
from app.services.config_service import ConfigService
from tests.support import (
    FakeNapCat,
    add_message,
    add_summary_task,
    create_group,
)


def _history_event(
    *,
    group_id: str = "10001",
    message_id: str = "h-0",
    when=None,
    text: str = "历史消息",
    segments: list[dict[str, Any]] | None = None,
    sender_id: str = "20001",
    self_id: str = "99999",
):
    when = when or now_utc()
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": int(group_id),
        "message_id": message_id,
        "time": int(when.replace(tzinfo=timezone.utc).timestamp()),
        "self_id": int(self_id),
        "sender": {"user_id": int(sender_id), "card": "张三", "nickname": "zs"},
        "message": segments
        if segments is not None
        else [{"type": "text", "data": {"text": text}}],
        "raw_message": text,
    }


def _builder(db):
    client = FakeNapCat()
    backfill = MessageBackfill(db, client, MessageCollector(db, client))
    return client, backfill


async def test_backfill_defaults_are_enabled_and_five_minutes(db):
    with db.session() as session:
        config = ConfigService(session)
        assert config.get_bool("message_backfill_enabled") is True
        assert config.get_int("message_backfill_interval_minutes") == 5


async def test_backfill_recovers_gap_after_last_stored_message(db):
    create_group(db)
    base = now_utc() - timedelta(hours=6)
    add_message(db, "10001", "h-0", "已有消息", base)
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(message_id="h-0", when=base, text="已有消息"),
        _history_event(message_id="h-1", when=base + timedelta(minutes=1), text="补采一"),
        _history_event(
            message_id="h-2",
            when=base + timedelta(minutes=2),
            segments=[
                {"type": "text", "data": {"text": "补采二"}},
                {
                    "type": "image",
                    "data": {
                        "filename": "a.jpg",
                        "file_size": 2048,
                        "url": "https://example.com/a.jpg",
                    },
                },
            ],
        ),
    ]

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.groups == 1
    assert stats.stored == 2
    assert stats.errors == 0
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 3
        rows = list(session.scalars(select(Message).order_by(Message.message_time)))
        assert [row.text_content for row in rows] == ["已有消息", "补采一", "补采二[图片]"]
        media = list(session.scalars(select(MediaFile)))
        assert len(media) == 1
        assert media[0].download_status == "pending"


async def test_backfill_null_cursor_recovers_hole_before_stored_message(db):
    create_group(db)
    now = now_utc()
    add_message(db, "10001", "stored", "实时消息", now - timedelta(minutes=30))
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(
            message_id="hole", when=now - timedelta(hours=6), text="断线缺口"
        ),
        _history_event(
            message_id="stored", when=now - timedelta(minutes=30), text="实时消息"
        ),
        _history_event(
            message_id="new", when=now - timedelta(minutes=10), text="新消息"
        ),
    ]

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.stored == 2
    with db.session() as session:
        texts = list(
            session.scalars(select(Message.text_content).order_by(Message.message_time))
        )
        assert texts == ["断线缺口", "实时消息", "新消息"]


async def test_backfill_is_idempotent_and_advances_cursor(db):
    create_group(db)
    base = now_utc() - timedelta(hours=1)
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(message_id="h-1", when=base, text="一"),
        _history_event(message_id="h-2", when=base + timedelta(minutes=1), text="二"),
    ]

    first = await backfill.run_once(lookback_hours=72)
    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "10001"))
        assert group.backfill_cursor_at is not None
    second = await backfill.run_once(lookback_hours=72)

    assert first.stored == 2
    assert second.stored == 0
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 2


async def test_backfill_pages_back_until_cursor(db):
    create_group(db)
    base = now_utc() - timedelta(hours=10)
    add_message(db, "10001", "h-4", "第4条", base + timedelta(minutes=4))
    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "10001"))
        group.backfill_cursor_at = base + timedelta(minutes=4)
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(
            message_id=f"h-{index}",
            when=base + timedelta(minutes=index),
            text=f"第{index}条",
        )
        for index in range(230)
    ]

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.stored == 225
    assert len(client.history_calls) >= 3
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 226
        oldest = session.scalar(select(Message).order_by(Message.message_time))
        assert oldest.text_content == "第4条"


async def test_backfill_respects_lookback_for_empty_group(db):
    create_group(db)
    now = now_utc()
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(message_id="old", when=now - timedelta(hours=100), text="太旧"),
        _history_event(message_id="new", when=now - timedelta(hours=1), text="近期"),
    ]

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.stored == 1
    with db.session() as session:
        message = session.scalar(select(Message))
        assert message.text_content == "近期"


async def test_backfill_does_not_move_last_seen_message_backwards(db):
    create_group(db)
    now = now_utc()
    live_at = (now - timedelta(minutes=1)).replace(microsecond=0)
    client = FakeNapCat(
        history_messages=[
            _history_event(
                message_id="older", when=now - timedelta(hours=2), text="更早的消息"
            ),
            _history_event(message_id="live", when=live_at, text="实时消息"),
        ]
    )
    collector = MessageCollector(db, client)
    await collector.handle_event(
        _history_event(message_id="live", when=live_at, text="实时消息")
    )
    backfill = MessageBackfill(db, client, collector)

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.stored == 1
    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "10001"))
        assert group.last_seen_message_at == live_at


async def test_backfill_requeues_empty_periods_that_now_have_messages(db):
    create_group(db)
    period_start = (now_utc() - timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0
    )
    period_end = period_start + timedelta(hours=1)
    task_id = add_summary_task(
        db, "10001", period_start, period_end, status="empty"
    )
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(
            message_id="h-1",
            when=period_start + timedelta(minutes=10),
            text="补采消息",
        )
    ]

    await backfill.run_once(lookback_hours=72)

    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        assert task.status == "queued"
        assert task.finished_at is None
        assert task.attempt_count == 0


async def test_backfill_skips_disabled_groups(db):
    create_group(db, enabled=False)
    client, backfill = _builder(db)
    client.history_messages = [
        _history_event(message_id="h-1", when=now_utc() - timedelta(minutes=5))
    ]

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.groups == 0
    assert stats.stored == 0
    assert client.history_calls == []


async def test_backfill_reports_napcat_failure_without_raising(db):
    create_group(db)
    client, backfill = _builder(db)
    client.history_error = NapCatError("模拟补采失败")

    stats = await backfill.run_once(lookback_hours=72)

    assert stats.groups == 1
    assert stats.errors == 1
    assert stats.stored == 0
    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "10001"))
        assert group.backfill_cursor_at is None
