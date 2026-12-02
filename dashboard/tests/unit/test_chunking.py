from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.summarization.context_builder import (
    chunk_messages,
    format_message_block,
    format_message_line,
    format_media_brief,
    focus_points_by_category,
)
from tests.support import beijing


def _messages(count: int) -> list[SimpleNamespace]:
    start = beijing(2026, 10, 3, 10, 0)
    return [
        SimpleNamespace(
            id=index + 1,
            message_time=start + timedelta(minutes=index),
            sender_id="20001",
            sender_name="张三",
            text_content=f"消息 {index}",
            is_recalled=False,
        )
        for index in range(count)
    ]


def test_3700_messages_become_four_chunks_of_1000():
    chunks = chunk_messages(_messages(3700), 1000)
    assert [chunk.chunk_index for chunk in chunks] == [1, 2, 3, 4]
    assert [chunk.message_count for chunk in chunks] == [1000, 1000, 1000, 700]
    assert chunks[0].message_start_id == 1
    assert chunks[0].message_end_id == 1000
    assert chunks[3].message_start_id == 3001
    assert chunks[3].message_end_id == 3700


def test_chunks_preserve_time_order():
    messages = _messages(25)
    chunks = chunk_messages(messages, 10)
    flattened = [message.id for chunk in chunks for message in chunk.messages]
    assert flattened == [message.id for message in messages]


def test_chunk_size_must_be_positive():
    with pytest.raises(ValueError):
        chunk_messages(_messages(1), 0)


def test_empty_message_list_has_no_chunks():
    assert chunk_messages([], 1000) == []


def test_message_line_marks_recalled_and_empty():
    message = SimpleNamespace(
        id=1,
        message_time=beijing(2026, 10, 3, 16, 5),
        sender_id="20001",
        sender_name="张三",
        text_content="原文",
        is_recalled=True,
    )
    line = format_message_line(message)
    assert "10-03 16:05" in line
    assert "张三(20001)" in line
    assert "[已撤回]" in line

    empty = SimpleNamespace(
        id=2,
        message_time=beijing(2026, 10, 3, 16, 6),
        sender_id="20002",
        sender_name="",
        text_content="",
        is_recalled=False,
    )
    assert "[空消息]" in format_message_line(empty)


def test_media_brief_and_grouping():
    media = {
        "images": [
            {"sender_id": "1", "sender_name": "张三", "count": 2},
            {"sender_id": "2", "sender_name": "李四", "count": 1},
        ],
        "videos": [{"sender_id": "1", "sender_name": "张三", "count": 1}],
        "files": [
            {"sender_name": "张三", "name": "a.pdf", "size_bytes": 1024}
        ],
    }
    assert format_media_brief(media) == "图片 3 张，视频 1 个，文件 1 个"
    assert format_media_brief(None) == "图片 0 张，视频 0 个，文件 0 个"

    grouped = focus_points_by_category(
        [
            {"category": "项目", "title": "A"},
            {"category": "项目", "title": "B"},
            {"title": "C"},
        ]
    )
    assert list(grouped) == ["项目", "其他"]
    assert len(grouped["项目"]) == 2


def test_format_message_block_joins_lines_in_order():
    block = format_message_block(_messages(2))
    lines = block.splitlines()
    assert len(lines) == 2
    assert "消息 0" in lines[0]
    assert "消息 1" in lines[1]
