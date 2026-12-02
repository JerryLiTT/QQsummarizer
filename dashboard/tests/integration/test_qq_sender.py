from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.exceptions import ConfigurationError, ValidationError
from app.core.timezone import now_utc
from app.database.models import QQSendTask
from app.senders.qq.qq_sender import QQSendTaskService
from app.services.config_service import ConfigService
from tests.support import (
    FakeNapCat,
    RecordingNotifier,
    add_summary,
    beijing,
    create_group,
)

START = beijing(2026, 10, 3, 10, 0)
END = beijing(2026, 10, 3, 11, 0)


def _summary(db, **kwargs) -> int:
    create_group(db)
    defaults = dict(
        short="本周期大家确认了报名名单，并安排了接口联调。",
        long="这是一段很长的长总结，QQ 不应发送这段内容。",
        focus=[
            {
                "category": "报名",
                "title": "报名截止",
                "content": "周五确认名单",
                "importance": "high",
            }
        ],
        media_info={
            "images": [{"sender_id": "1", "sender_name": "张三", "count": 2}],
            "videos": [],
            "files": [],
        },
    )
    defaults.update(kwargs)
    return add_summary(db, "10001", START, END, **defaults)


def _set(db, values: dict) -> None:
    with db.session() as session:
        ConfigService(session).update(values)


def _task(db, task_id: int) -> QQSendTask:
    with db.session() as session:
        return session.get(QQSendTask, task_id)


def test_enqueue_requires_recipient_and_enabled_switch(db):
    summary_id = _summary(db)
    service = QQSendTaskService(db, FakeNapCat())
    with pytest.raises(ConfigurationError):
        service.enqueue_for_summary(summary_id)

    _set(db, {"qq_default_recipient": "abc"})
    with pytest.raises(ValidationError):
        service.enqueue_for_summary(summary_id)

    _set(db, {"qq_default_recipient": "123456", "qq_global_enabled": False})
    with pytest.raises(ConfigurationError):
        service.enqueue_for_summary(summary_id)


def test_auto_enqueue_is_idempotent_per_summary_and_recipient(db):
    summary_id = _summary(db)
    _set(db, {"qq_default_recipient": "123456"})
    service = QQSendTaskService(db, FakeNapCat())

    first = service.enqueue_for_summary(summary_id)
    second = service.enqueue_for_summary(summary_id)
    assert first.id == second.id

    manual = service.enqueue_for_summary(summary_id, is_manual=True)
    assert manual.id != first.id
    assert manual.is_manual is True

    other = service.enqueue_for_summary(summary_id, recipient_qq="654321")
    assert other.id not in {first.id, manual.id}


def test_render_contains_short_focus_and_media_but_not_long_summary(db):
    summary_id = _summary(db)
    _set(db, {"qq_default_recipient": "123456"})
    service = QQSendTaskService(db, FakeNapCat())
    task = service.enqueue_for_summary(summary_id)

    text = "\n".join(part["text"] for part in task.message_payload["parts"])
    assert "本周期大家确认了报名名单" in text
    assert "【报名】" in text
    assert "图片 2 张" in text
    assert "这是一段很长的长总结" not in text


async def test_process_next_sends_all_parts_and_marks_sent(db):
    summary_id = _summary(db, short="很长的短总结。" * 60)
    _set(db, {"qq_default_recipient": "123456", "qq_message_max_length": 150})
    client = FakeNapCat()
    service = QQSendTaskService(db, client)
    task = service.enqueue_for_summary(summary_id)
    assert len(task.message_payload["parts"]) > 1

    assert await service.process_next() is True

    stored = _task(db, task.id)
    assert stored.status == "sent"
    assert stored.sent_at is not None
    assert stored.retry_after_at is None
    assert stored.message_payload["sent_count"] == len(
        stored.message_payload["parts"]
    )
    assert all(part["sent"] for part in stored.message_payload["parts"])
    assert len(client.sent) == len(stored.message_payload["parts"])
    assert client.sent[0][0] == "123456"
    assert all(f"({index}/{len(client.sent)})" in text for index, (_, text) in enumerate(client.sent, start=1))


async def test_failed_part_retries_without_resending_sent_parts(db):
    summary_id = _summary(db, short="很长的短总结。" * 60)
    _set(db, {"qq_default_recipient": "123456", "qq_message_max_length": 150})
    client = FakeNapCat(fail_on_calls={2})
    notifier = RecordingNotifier()
    service = QQSendTaskService(db, client, notifier=notifier)
    task = service.enqueue_for_summary(summary_id)
    total_parts = len(task.message_payload["parts"])
    assert total_parts >= 3

    assert await service.process_next() is True
    stored = _task(db, task.id)
    assert stored.status == "retrying"
    assert stored.retry_count == 1
    assert stored.retry_after_at is not None
    assert stored.message_payload["sent_count"] == 1
    assert stored.message_payload["parts"][0]["sent"] is True
    assert len(client.sent) == 2
    assert notifier.messages == []

    with db.session() as session:
        row = session.get(QQSendTask, task.id)
        row.retry_after_at = now_utc() - timedelta(seconds=1)

    assert await service.process_next() is True
    stored = _task(db, task.id)
    assert stored.status == "sent"
    assert stored.message_payload["sent_count"] == total_parts
    # Part 1 was sent exactly once; only the failed part was retried.
    assert len(client.sent) == total_parts + 1


async def test_exhausted_retries_fail_and_notify_admin(db):
    summary_id = _summary(db)
    _set(db, {"qq_default_recipient": "123456", "qq_max_retries": 0})
    client = FakeNapCat(fail_on_calls={1})
    notifier = RecordingNotifier()
    service = QQSendTaskService(db, client, notifier=notifier)
    task = service.enqueue_for_summary(summary_id)

    assert await service.process_next() is True

    stored = _task(db, task.id)
    assert stored.status == "failed"
    assert "模拟 NapCat 发送失败" in stored.last_error
    assert stored.max_retries == 0
    assert len(notifier.messages) == 1
    assert "QQ发送失败" in notifier.messages[0]
    assert str(summary_id) in notifier.messages[0]


async def test_retry_task_requeues_and_sends_again(db):
    summary_id = _summary(db)
    _set(db, {"qq_default_recipient": "123456", "qq_max_retries": 0})
    service = QQSendTaskService(db, FakeNapCat(fail_on_calls={1}))
    task = service.enqueue_for_summary(summary_id)
    await service.process_next()
    assert _task(db, task.id).status == "failed"

    retried = service.retry_task(task.id)
    assert retried.status == "queued"
    assert retried.last_error == ""
    assert retried.retry_after_at is None


async def test_cancel_and_retry_state_guards(db):
    summary_id = _summary(db)
    _set(db, {"qq_default_recipient": "123456"})
    service = QQSendTaskService(db, FakeNapCat())
    task = service.enqueue_for_summary(summary_id)

    cancelled = service.cancel_task(task.id)
    assert cancelled.status == "failed"
    assert cancelled.last_error == "管理员取消"

    with db.session() as session:
        session.get(QQSendTask, task.id).status = "sent"
    with pytest.raises(ValidationError):
        service.cancel_task(task.id)

    with db.session() as session:
        session.get(QQSendTask, task.id).status = "sending"
    with pytest.raises(ValidationError):
        service.retry_task(task.id)


@pytest.mark.asyncio
async def test_global_switch_pauses_queued_send(db):
    _set(db, {"qq_default_recipient": "123456"})
    summary_id = _summary(db)
    napcat = FakeNapCat()
    service = QQSendTaskService(db, napcat)
    task = service.enqueue_for_summary(summary_id)

    _set(db, {"qq_global_enabled": False})
    assert await service.process_next() is False
    assert napcat.sent == []
    assert _task(db, task.id).status == "queued"
