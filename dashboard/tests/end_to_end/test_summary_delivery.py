"""End-to-end scenarios 1, 2, 3, 6, 7, 8, 15, 16 and 20 from the spec.

Every external boundary (AI web page, NapCat, Outlook) is replaced by the
deterministic fakes in ``tests.support``. These tests exercise the real
application code paths around those boundaries; they do not claim that a real
DeepSeek/Doubao page, QQ account or mailbox was used.
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import select

from app.ai.provider_manager import ProviderManager
from app.core.exceptions import ProviderError, ProviderLoginRequired
from app.database.models import QQSendTask, Summary, SummaryTask
from app.database.repositories import summaries as summary_repo
from app.scheduler.recovery import recover_on_startup
from app.scheduler.task_queue import enqueue_due_tasks
from app.senders.qq.qq_sender import QQSendTaskService
from app.summarization.summary_service import SummaryService
from tests.support import (
    FakeAI,
    FakeNapCat,
    FakeWebProvider,
    RecordingNotifier,
    add_message,
    add_summary,
    add_summary_task,
    after_summary_callback,
    beijing,
    create_group,
    make_messages,
    set_configs,
)

START = beijing(2026, 10, 3, 10, 0)
END = beijing(2026, 10, 3, 11, 0)

CHUNK_START = beijing(2026, 9, 28, 0, 0)
CHUNK_END = beijing(2026, 10, 1, 0, 0)


def _qq(db, napcat, notifier) -> QQSendTaskService:
    return QQSendTaskService(db, napcat, notifier=notifier)


async def test_case1_single_group_summary_is_delivered_to_qq(db):
    create_group(db)
    add_message(db, "10001", "m1", "今天接口联调完成", beijing(2026, 10, 3, 10, 5))
    add_message(db, "10001", "m2", "周五截止报名", beijing(2026, 10, 3, 10, 6))
    napcat = FakeNapCat()
    notifier = RecordingNotifier()
    qq = _qq(db, napcat, notifier)
    set_configs(db, {"qq_default_recipient": "123456"})
    service = SummaryService(db, FakeAI())
    service.set_after_summary(after_summary_callback(db, qq, notifier))
    add_summary_task(db, "10001", START, END)

    summary = await service.process_next()

    assert summary is not None
    with db.session() as session:
        task = session.get(SummaryTask, summary.summary_task_id)
        assert task is not None and task.status == "success"
        qq_task = session.scalar(select(QQSendTask))
    assert qq_task is not None
    assert qq_task.status == "queued"
    assert qq_task.recipient_qq == "123456"
    assert qq_task.summary_id == summary.id

    assert await qq.process_next() is True
    assert len(napcat.sent) == 1
    recipient, text = napcat.sent[0]
    assert recipient == "123456"
    assert "【群聊：测试群】" in text
    assert summary.short_summary in text
    assert "第一段" not in text  # QQ only carries the short summary
    assert "接口联调完成" in text


async def test_case2_multiple_groups_each_get_their_own_summary(db):
    create_group(db, "10001", "一群")
    create_group(db, "10002", "二群")
    add_message(db, "10001", "a1", "一群消息", beijing(2026, 10, 3, 10, 5))
    add_message(db, "10002", "b1", "二群消息", beijing(2026, 10, 3, 10, 6))
    napcat = FakeNapCat()
    notifier = RecordingNotifier()
    qq = _qq(db, napcat, notifier)
    set_configs(db, {"qq_default_recipient": "123456"})
    service = SummaryService(db, FakeAI())
    service.set_after_summary(after_summary_callback(db, qq, notifier))
    add_summary_task(db, "10001", START, END)
    add_summary_task(db, "10002", START, END)

    first = await service.process_next()
    second = await service.process_next()

    assert first is not None and second is not None
    assert {first.group_id, second.group_id} == {"10001", "10002"}
    with db.session() as session:
        rows = list(session.scalars(select(Summary)))
        assert len(rows) == 2
        assert all(row.version == 1 for row in rows)
        assert len(list(session.scalars(select(QQSendTask)))) == 2

    assert await qq.process_next() is True
    assert await qq.process_next() is True
    assert len(napcat.sent) == 2
    texts = [text for _recipient, text in napcat.sent]
    assert any("【群聊：一群】" in text for text in texts)
    assert any("【群聊：二群】" in text for text in texts)


async def test_case3_empty_period_creates_no_summary_and_no_qq(db):
    create_group(db)
    napcat = FakeNapCat()
    notifier = RecordingNotifier()
    qq = _qq(db, napcat, notifier)
    set_configs(db, {"qq_default_recipient": "123456"})
    ai = FakeAI()
    service = SummaryService(db, ai)
    service.set_after_summary(after_summary_callback(db, qq, notifier))
    task_id = add_summary_task(db, "10001", START, END)

    assert await service.process_next() is None

    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        assert task is not None and task.status == "empty"
        assert "未调用 AI" in task.error
        assert list(session.scalars(select(Summary))) == []
        assert list(session.scalars(select(QQSendTask))) == []
    assert ai.prompts == []
    assert napcat.sent == []
    assert notifier.messages == []


async def test_case6_3700_messages_produce_one_final_summary_version(db):
    create_group(db, period=4320)
    make_messages(db, "10001", CHUNK_START, 3700)
    ai = FakeAI()
    service = SummaryService(db, ai)
    task_id = add_summary_task(db, "10001", CHUNK_START, CHUNK_END)

    summary = await service.process_next()

    assert summary is not None
    assert summary.source_message_count == 3700
    assert summary.version == 1
    with db.session() as session:
        rows = list(session.scalars(select(Summary)))
        assert len(rows) == 1
        chunks = summary_repo.task_chunks(session, task_id)
        assert [chunk.chunk_index for chunk in chunks] == [1, 2, 3, 4]
        assert [chunk.message_count for chunk in chunks] == [1000, 1000, 1000, 700]
        assert all(chunk.status == "success" for chunk in chunks)
    assert len(ai.prompts) == 5  # four chunks + one final pass
    for index in range(1, 5):
        assert f"第 {index} 段中间摘要" in ai.prompts[-1]


async def test_case7_deepseek_failure_falls_back_to_doubao(db):
    create_group(db)
    add_message(db, "10001", "m1", "需要总结的消息", beijing(2026, 10, 3, 10, 5))
    set_configs(
        db, {"deepseek_max_retries": 0, "doubao_max_retries": 0}
    )
    manager = ProviderManager(
        db, SimpleNamespace(started=True), notifier=RecordingNotifier()
    )
    deepseek = FakeWebProvider(
        name="deepseek",
        display_name="DeepSeek",
        error=ProviderError("模拟 DeepSeek 失败"),
    )
    doubao = FakeWebProvider(name="doubao", display_name="豆包")
    manager._providers = {"deepseek": deepseek, "doubao": doubao}  # type: ignore[assignment]
    add_summary_task(db, "10001", START, END)

    summary = await SummaryService(db, manager).process_next()

    assert summary is not None
    assert summary.ai_provider == "doubao"
    assert len(deepseek.calls) == 1
    assert len(doubao.calls) == 1
    assert manager.states["deepseek"].status == "error"
    assert manager.states["doubao"].status == "ok"


async def test_case8_login_required_pauses_ai_and_notifies_admin(db):
    create_group(db)
    add_message(db, "10001", "m1", "需要总结的消息", beijing(2026, 10, 3, 10, 5))
    notifier = RecordingNotifier()
    manager = ProviderManager(db, SimpleNamespace(started=True), notifier=notifier)
    deepseek = FakeWebProvider(
        name="deepseek",
        display_name="DeepSeek",
        error=ProviderLoginRequired("DeepSeek 需要重新登录"),
    )
    doubao = FakeWebProvider(name="doubao", display_name="豆包")
    manager._providers = {"deepseek": deepseek, "doubao": doubao}  # type: ignore[assignment]
    task_id = add_summary_task(db, "10001", START, END)

    assert await SummaryService(db, manager).process_next() is None

    assert manager.paused is True
    assert manager.states["deepseek"].status == "needs_login"
    assert doubao.calls == []
    assert len(notifier.messages) == 1
    assert "重新登录" in notifier.messages[0]
    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        assert task is not None and task.status == "queued"
        assert list(session.scalars(select(Summary))) == []


async def test_case15_manual_resummarize_adds_version_and_does_not_send(db):
    create_group(db)
    add_message(db, "10001", "m1", "消息", beijing(2026, 10, 3, 10, 5))
    add_summary(db, "10001", START, END, short="旧版本短总结")
    napcat = FakeNapCat()
    notifier = RecordingNotifier()
    qq = _qq(db, napcat, notifier)
    set_configs(db, {"qq_default_recipient": "123456"})
    service = SummaryService(db, FakeAI())
    service.set_after_summary(after_summary_callback(db, qq, notifier))
    task_id = add_summary_task(
        db,
        "10001",
        START,
        END,
        is_auto=False,
        requested_by="admin",
        prompt_version_id=None,
    )

    summary = await service.process_next()

    assert summary is not None
    assert summary.version == 2
    assert summary.short_summary != "旧版本短总结"
    with db.session() as session:
        assert len(list(session.scalars(select(Summary)))) == 2
        assert list(session.scalars(select(QQSendTask))) == []
        task = session.get(SummaryTask, task_id)
        assert task is not None and task.status == "success"
    assert napcat.sent == []


async def test_case16_manual_send_uses_the_saved_new_summary(db):
    create_group(db)
    add_message(db, "10001", "m1", "消息", beijing(2026, 10, 3, 10, 5))
    add_summary(db, "10001", START, END, short="旧版本短总结")
    napcat = FakeNapCat()
    notifier = RecordingNotifier()
    qq = _qq(db, napcat, notifier)
    service = SummaryService(db, FakeAI())
    service.set_after_summary(after_summary_callback(db, qq, notifier))
    add_summary_task(db, "10001", START, END, is_auto=False, requested_by="admin")

    summary = await service.process_next()
    assert summary is not None and summary.version == 2
    task = qq.enqueue_for_summary(
        summary.id, recipient_qq="654321", is_manual=True
    )
    assert task.is_manual is True

    assert await qq.process_next() is True
    assert len(napcat.sent) == 1
    recipient, text = napcat.sent[0]
    assert recipient == "654321"
    assert summary.short_summary in text
    assert "旧版本短总结" not in text


async def test_case20_restart_does_not_recreate_a_successful_period(db):
    create_group(db, created_at=beijing(2026, 10, 3, 9, 5))
    add_message(db, "10001", "m1", "消息", beijing(2026, 10, 3, 9, 10))
    now = beijing(2026, 10, 3, 10, 30)

    assert enqueue_due_tasks(db, now=now) == 1
    service = SummaryService(db, FakeAI())
    summary = await service.process_next()
    assert summary is not None

    # A second scheduler tick and a simulated process restart must not queue the
    # already-summarised period again.
    assert enqueue_due_tasks(db, now=now) == 0
    counts = recover_on_startup(db)
    assert counts["summary_tasks"] == 0
    assert enqueue_due_tasks(db, now=now) == 0

    with db.session() as session:
        tasks = list(session.scalars(select(SummaryTask)))
        assert len(tasks) == 1
        assert tasks[0].status == "success"
        assert len(list(session.scalars(select(Summary)))) == 1
