from __future__ import annotations

from datetime import timedelta

from app.database.repositories import groups as group_repo
from app.database.repositories import messages as messages_repo
from app.messages.normalizer import media_row_values, message_row_values
from app.napcat.message_parser import (
    fallback_message_id,
    normalize_message,
    parse_recall,
    parse_segments,
)
from tests.support import add_message, beijing, create_group


def _event(**overrides):
    event = {
        "post_type": "message",
        "message_type": "group",
        "group_id": 10001,
        "message_id": 555,
        "time": 1790000000,
        "self_id": 99999,
        "sender": {"user_id": 20001, "card": "张三", "nickname": "zhangsan"},
        "message": [{"type": "text", "data": {"text": "hello"}}],
        "raw_message": "hello",
    }
    event.update(overrides)
    return event


def test_non_message_events_are_ignored():
    assert normalize_message(_event(post_type="meta_event"), "1") is None


def test_private_messages_are_ignored():
    assert normalize_message(_event(message_type="private"), "1") is None


def test_group_message_is_normalized():
    message = normalize_message(_event(), "99999")
    assert message is not None
    assert message.group_id == "10001"
    assert message.message_id == "555"
    assert message.sender_id == "20001"
    assert message.sender_name == "张三"
    assert message.text_content == "hello"
    assert message.is_self_message is False


def test_self_message_is_flagged():
    message = normalize_message(_event(sender={"user_id": 99999, "card": ""}), "99999")
    assert message is not None
    assert message.is_self_message is True
    assert message.sender_name == "99999"


def test_message_sent_events_are_normalized_as_self_messages():
    message = normalize_message(
        _event(
            post_type="message_sent",
            sender={"user_id": 99999, "card": "机器人"},
            message=[{"type": "text", "data": {"text": "测试消息"}}],
            raw_message="测试消息",
        ),
        "99999",
    )
    assert message is not None
    assert message.group_id == "10001"
    assert message.is_self_message is True
    assert message.text_content == "测试消息"


def test_missing_message_id_uses_stable_fallback():
    event = _event(message_id=None)
    first = normalize_message(event, "1")
    second = normalize_message(event, "1")
    assert first is not None and second is not None
    assert first.message_id == second.message_id
    assert first.message_id.startswith("fb-")


def test_fallback_message_id_changes_with_content():
    first = fallback_message_id("1", "2", beijing(2026, 10, 3, 10, 0), "a")
    second = fallback_message_id("1", "2", beijing(2026, 10, 3, 10, 0), "b")
    assert first != second


def test_segments_cover_text_mentions_images_videos_files_and_voice():
    segments = [
        {"type": "text", "data": {"text": "看这里 "}},
        {"type": "at", "data": {"name": "李四"}},
        {"type": "face", "data": {"id": "1"}},
        {
            "type": "image",
            "data": {"filename": "a.jpg", "file_size": 2048, "url": "https://x/a.jpg"},
        },
        {
            "type": "video",
            "data": {"name": "v.mp4", "file_size": 4096, "file": "v.mp4"},
        },
        {
            "type": "file",
            "data": {"name": "doc.pdf", "size": 8192, "file_id": "fid-1", "busid": 7},
        },
        {"type": "record", "data": {"file": "voice.amr"}},
        {"type": "reply", "data": {"id": "42"}},
    ]
    text, reply_to, media = parse_segments(
        segments,
        self_id="1",
        group_id="1",
        sender_id="2",
        message_time=beijing(2026, 10, 3, 10, 0),
        raw_message="raw",
    )
    assert "看这里" in text
    assert "@李四" in text
    assert "[图片]" in text
    assert "[视频：v.mp4，4.0 KB]" in text
    assert "[文件：doc.pdf，8.0 KB]" in text
    assert "[语音]" in text
    assert reply_to == "42"
    assert [item.media_type for item in media] == ["image", "video", "file"]
    assert [item.size_bytes for item in media] == [2048, 4096, 8192]
    assert all("voice" not in item.media_type for item in media)


def test_empty_segments_fall_back_to_raw_message():
    text, reply_to, media = parse_segments(
        [],
        self_id="1",
        group_id="1",
        sender_id="2",
        message_time=beijing(2026, 10, 3, 10, 0),
        raw_message="纯文本事件",
    )
    assert text == "纯文本事件"
    assert reply_to is None
    assert media == []


def test_recall_notice_is_parsed():
    info = parse_recall(
        {
            "post_type": "notice",
            "notice_type": "group_recall",
            "group_id": 10001,
            "message_id": 555,
            "user_id": 20001,
            "operator_id": 30001,
            "time": 1790000000,
        }
    )
    assert info is not None
    assert info.group_id == "10001"
    assert info.message_id == "555"
    assert info.operator_id == "30001"


def test_non_recall_notice_is_ignored():
    assert parse_recall({"post_type": "notice", "notice_type": "group_increase"}) is None
    assert parse_recall({"post_type": "message"}) is None


def test_message_dedupe_is_per_group(db):
    create_group(db)
    values = {
        "group_id": "10001",
        "message_id": "m-1",
        "sender_id": "2",
        "sender_name": "张三",
        "message_time": beijing(2026, 10, 3, 10, 0),
        "message_type": "group",
        "text_content": "hello",
        "message_segments_json": [],
        "reply_to_message_id": None,
        "is_self_message": False,
        "is_recalled": False,
        "raw_json": "{}",
    }
    with db.session() as session:
        first, created = messages_repo.insert_message(session, **values)
        second, created_again = messages_repo.insert_message(session, **values)
        assert created is True
        assert created_again is False
        assert first.id == second.id


def test_same_message_id_in_another_group_is_allowed(db):
    create_group(db, "10001")
    create_group(db, "10002", "另一个群")
    add_message(db, "10001", "same-id", "a", beijing(2026, 10, 3, 10, 0))
    add_message(db, "10002", "same-id", "b", beijing(2026, 10, 3, 10, 0))
    with db.session() as session:
        assert messages_repo.count_period_messages(
            session,
            "10001",
            beijing(2026, 10, 3, 9, 0),
            beijing(2026, 10, 3, 11, 0),
        ) == 1
        assert messages_repo.count_period_messages(
            session,
            "10002",
            beijing(2026, 10, 3, 9, 0),
            beijing(2026, 10, 3, 11, 0),
        ) == 1


def test_period_messages_excludes_self_and_uses_half_open_range(db):
    create_group(db)
    start = beijing(2026, 10, 3, 10, 0)
    end = beijing(2026, 10, 3, 11, 0)
    add_message(db, "10001", "before", "before", start - timedelta(seconds=1))
    add_message(db, "10001", "at-start", "at start", start)
    add_message(db, "10001", "self", "self", start + timedelta(minutes=1), is_self=True)
    add_message(db, "10001", "normal", "normal", start + timedelta(minutes=2))
    add_message(db, "10001", "at-end", "at end", end)

    with db.session() as session:
        rows = messages_repo.period_messages(session, "10001", start, end)
        assert [row.message_id for row in rows] == ["at-start", "normal"]
        rows_with_self = messages_repo.period_messages(
            session, "10001", start, end, include_self=True
        )
        assert [row.message_id for row in rows_with_self] == ["at-start", "self", "normal"]


def test_recalled_messages_stay_visible_and_flagged(db):
    create_group(db)
    start = beijing(2026, 10, 3, 10, 0)
    add_message(db, "10001", "m-1", "原文", start, recalled=True)
    with db.session() as session:
        rows = messages_repo.period_messages(
            session, "10001", start, start + timedelta(hours=1)
        )
        assert len(rows) == 1
        assert rows[0].is_recalled is True
        assert rows[0].text_content == "原文"


def test_normalizer_row_values_are_ready_for_repository(db):
    create_group(db)
    message = normalize_message(
        _event(
            message=[
                {"type": "text", "data": {"text": "hi"}},
                {"type": "image", "data": {"filename": "a.png", "file_size": 10}},
            ]
        ),
        "99999",
    )
    assert message is not None
    with db.session() as session:
        row, created = messages_repo.insert_message(
            session, **message_row_values(message)
        )
        assert created is True
        for descriptor in message.media:
            messages_repo.add_media(
                session, **media_row_values(message, descriptor)
            )
    with db.session() as session:
        media = messages_repo.pending_media(session)
        assert len(media) == 1
        assert media[0].media_type == "image"
        assert media[0].download_status == "pending"
