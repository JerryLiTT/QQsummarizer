from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app.core.exceptions import ProviderError
from app.database.models import Summary, SummaryChunk, SummaryTask
from app.summarization.summary_service import SummaryService
from tests.support import (
    FINAL_AI_TEXT,
    FakeAI,
    add_media,
    add_message,
    add_summary,
    add_summary_task,
    beijing,
    create_group,
    make_messages,
)

START = beijing(2026, 10, 3, 10, 0)
END = beijing(2026, 10, 3, 11, 0)


def _service(db, ai, after=None) -> SummaryService:
    return SummaryService(db, ai, after_summary=after)


async def test_successful_summary_is_stored_with_structured_fields(db):
    create_group(db)
    add_message(db, "10001", "m1", "项目接口联调完成", beijing(2026, 10, 3, 10, 5))
    add_message(db, "10001", "m2", "周五报名截止", beijing(2026, 10, 3, 10, 20))
    add_media(
        db,
        "10001",
        "m3",
        "image",
        beijing(2026, 10, 3, 10, 30),
        sender_name="张三",
        filename="a.jpg",
    )
    add_media(
        db,
        "10001",
        "m4",
        "file",
        beijing(2026, 10, 3, 10, 40),
        sender_name="李四",
        filename="计划.pdf",
        size=2048,
    )
    task_id = add_summary_task(db, "10001", START, END)
    ai = FakeAI()
    delivered: list[int] = []

    async def after(summary_id: int) -> None:
        delivered.append(summary_id)

    summary = await _service(db, ai, after).process_next()

    assert summary is not None
    assert delivered == [summary.id]
    with db.session() as session:
        stored = session.get(Summary, summary.id)
        task = session.get(SummaryTask, task_id)
    assert stored.short_summary == "本周期大家讨论了项目进度和报名安排。"
    assert "接口联调" in stored.long_summary
    assert len(stored.focus_points_json) == 2
    assert stored.focus_points_json[0]["importance"] == "high"
    assert stored.source_message_count == 2
    assert stored.version == 1
    assert stored.ai_provider == "deepseek"
    assert stored.summary_task_id == task_id
    assert stored.media_info_json["images"][0]["count"] == 1
    assert stored.media_info_json["files"][0]["name"] == "计划.pdf"
    assert task.status == "success"
    assert task.attempt_count == 1
    assert task.ai_provider == "deepseek"
    prompt = ai.prompts[0]
    assert "项目接口联调完成" in prompt
    assert "周五报名截止" in prompt
    assert "测试群" in prompt


async def test_empty_period_finishes_without_calling_ai(db):
    create_group(db)
    task_id = add_summary_task(db, "10001", START, END)
    ai = FakeAI()

    assert await _service(db, ai).process_next() is None

    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        assert session.scalar(select(Summary)) is None
    assert task.status == "empty"
    assert "未调用 AI" in task.error
    assert ai.prompts == []


async def test_paused_provider_leaves_task_queued(db):
    create_group(db)
    add_message(db, "10001", "m1", "hello", beijing(2026, 10, 3, 10, 5))
    task_id = add_summary_task(db, "10001", START, END)
    ai = FakeAI(paused=True)

    assert await _service(db, ai).process_next() is None

    with db.session() as session:
        assert session.get(SummaryTask, task_id).status == "queued"
    assert ai.prompts == []


async def test_invalid_output_is_corrected_before_saving(db):
    create_group(db)
    add_message(db, "10001", "m1", "hello", beijing(2026, 10, 3, 10, 5))
    add_summary_task(db, "10001", START, END)
    ai = FakeAI(["这不是要求的格式", FINAL_AI_TEXT])

    summary = await _service(db, ai).process_next()

    assert summary is not None
    assert len(ai.prompts) == 2
    assert "你上一次的输出不符合要求" in ai.prompts[1]
    assert "这不是要求的格式" in ai.prompts[1]


async def test_double_invalid_output_fails_task_without_summary(db):
    create_group(db)
    add_message(db, "10001", "m1", "hello", beijing(2026, 10, 3, 10, 5))
    task_id = add_summary_task(db, "10001", START, END)
    ai = FakeAI(["坏输出一", "坏输出二"])

    assert await _service(db, ai).process_next() is None

    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        assert session.scalar(select(Summary)) is None
    assert task.status == "failed"
    assert "修正后仍不可用" in task.error
    assert len(ai.prompts) == 2


async def test_manual_task_prefers_requested_provider(db):
    create_group(db)
    add_message(db, "10001", "m1", "hello", beijing(2026, 10, 3, 10, 5))
    task_id = add_summary_task(
        db, "10001", START, END, is_auto=False, requested_by="admin"
    )
    with db.session() as session:
        session.get(SummaryTask, task_id).ai_provider = "doubao"
    ai = FakeAI()

    summary = await _service(db, ai).process_next()

    assert summary is not None
    assert summary.ai_provider == "doubao"
    assert summary.created_by == "admin"


async def test_large_period_chunks_and_resumes_after_failure(db):
    create_group(db)
    start = beijing(2026, 10, 2, 0, 0)
    end = start + timedelta(days=2)
    make_messages(db, "10001", start, 2500)
    task_id = add_summary_task(db, "10001", start, end)
    ai = FakeAI(
        [
            "第一段中间摘要",
            "第二段中间摘要",
            ProviderError("第三段模拟失败"),
            "第三段中间摘要",
            FINAL_AI_TEXT,
        ]
    )
    service = _service(db, ai)

    assert await service.process_next() is None
    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        chunks = list(
            session.scalars(
                select(SummaryChunk)
                .where(SummaryChunk.summary_task_id == task_id)
                .order_by(SummaryChunk.chunk_index)
            )
        )
    assert task.status == "failed"
    assert [chunk.status for chunk in chunks] == ["success", "success", "failed"]
    assert [chunk.message_count for chunk in chunks] == [1000, 1000, 500]
    assert chunks[0].interim_summary == "第一段中间摘要"
    assert "第三段模拟失败" in chunks[2].error

    with db.session() as session:
        service.retry_task(task_id)
        task = session.get(SummaryTask, task_id)
        assert task.status == "queued"
        assert task.attempt_count == 0

    summary = await service.process_next()
    assert summary is not None
    assert len(ai.prompts) == 5
    assert "第 3/3 段消息" in ai.prompts[3]
    final_prompt = ai.prompts[4]
    assert "【第1段摘要】" in final_prompt
    assert "第一段中间摘要" in final_prompt
    assert "第二段中间摘要" in final_prompt
    assert "第三段中间摘要" in final_prompt
    with db.session() as session:
        task = session.get(SummaryTask, task_id)
        chunks = list(
            session.scalars(
                select(SummaryChunk)
                .where(SummaryChunk.summary_task_id == task_id)
                .order_by(SummaryChunk.chunk_index)
            )
        )
    assert task.status == "success"
    assert [chunk.status for chunk in chunks] == ["success"] * 3
    assert summary.source_message_count == 2500


async def test_context_includes_previous_summary_and_prior_period_tail(db):
    create_group(db)
    add_summary(
        db,
        "10001",
        beijing(2026, 10, 3, 9, 0),
        beijing(2026, 10, 3, 10, 0),
        long="上一周期总结XYZ",
    )
    make_messages(db, "10001", beijing(2026, 10, 3, 8, 0), 60, prefix="old")
    add_message(db, "10001", "now-1", "本周期消息ABC", beijing(2026, 10, 3, 10, 5))
    add_summary_task(db, "10001", START, END)
    ai = FakeAI()

    summary = await _service(db, ai).process_next()

    assert summary is not None
    prompt = ai.prompts[0]
    assert "上一周期总结XYZ" in prompt
    assert "本周期消息ABC" in prompt
    # Only the last 50 messages of the period before the previous one.
    assert "第 59 条消息" in prompt
    assert "第 0 条消息" not in prompt
    assert "第 9 条消息" not in prompt


async def test_generation_from_same_period_creates_next_version(db):
    create_group(db)
    add_message(db, "10001", "m1", "hello", beijing(2026, 10, 3, 10, 5))
    add_summary(
        db,
        "10001",
        START,
        END,
        version=1,
        long="旧版本总结",
        short="旧版本",
    )
    add_summary_task(db, "10001", START, END, is_auto=False)

    summary = await _service(db, FakeAI()).process_next()

    assert summary is not None
    assert summary.version == 2
    assert summary.short_summary == "本周期大家讨论了项目进度和报名安排。"
