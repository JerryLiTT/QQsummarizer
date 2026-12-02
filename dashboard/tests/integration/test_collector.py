from __future__ import annotations

from datetime import timezone

from sqlalchemy import func, select

from app.database.models import MediaFile, Message, RecallEvent
from app.database.repositories import messages as messages_repo
from app.messages.collector import MessageCollector
from tests.support import FakeNapCat, beijing, create_group


def _event(
    *,
    group_id: str = "10001",
    message_id: str = "m-1",
    text: str = "hello",
    when=None,
    sender_id: str = "20001",
    segments=None,
    self_id: str = "99999",
    post_type: str = "message",
):
    when = when or beijing(2026, 10, 3, 10, 5)
    return {
        "post_type": post_type,
        "message_type": "group",
        "group_id": int(group_id),
        "message_id": int(message_id) if message_id.isdigit() else message_id,
        "time": int(when.replace(tzinfo=timezone.utc).timestamp()),
        "self_id": int(self_id),
        "sender": {"user_id": int(sender_id), "card": "张三", "nickname": "zs"},
        "message": segments
        if segments is not None
        else [{"type": "text", "data": {"text": text}}],
        "raw_message": text,
    }


def _notice(message_id: str = "m-1", group_id: str = "10001"):
    return {
        "post_type": "notice",
        "notice_type": "group_recall",
        "group_id": int(group_id),
        "message_id": int(message_id) if message_id.isdigit() else message_id,
        "user_id": 20001,
        "operator_id": 20001,
        "time": int(beijing(2026, 10, 3, 10, 10).replace(tzinfo=timezone.utc).timestamp()),
    }


async def test_group_event_is_stored_once(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(_event())
    await collector.handle_event(_event())

    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 1
        message = session.scalar(select(Message))
        assert message.text_content == "hello"
        assert message.is_self_message is False


async def test_self_message_is_stored_and_flagged(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(_event(sender_id="99999", text="我是机器人"))
    with db.session() as session:
        message = session.scalar(select(Message))
        assert message.is_self_message is True


async def test_message_sent_event_from_service_account_is_stored(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(
        _event(
            post_type="message_sent",
            message_id="m-sent",
            sender_id="99999",
            text="我发出的消息",
        )
    )
    with db.session() as session:
        message = session.scalar(select(Message))
        assert message is not None
        assert message.message_id == "m-sent"
        assert message.is_self_message is True
        assert message.text_content == "我发出的消息"


async def test_disabled_or_unknown_groups_are_ignored(db):
    create_group(db, enabled=False)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(_event(group_id="10001"))
    await collector.handle_event(_event(group_id="99999", message_id="m-2"))
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 0


async def test_media_descriptor_is_persisted_as_pending(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(
        _event(
            segments=[
                {"type": "text", "data": {"text": "看图"}},
                {
                    "type": "image",
                    "data": {
                        "filename": "a.jpg",
                        "file_size": 2048,
                        "url": "https://example.com/a.jpg",
                    },
                },
                {"type": "record", "data": {"file": "voice.amr"}},
            ]
        )
    )
    with db.session() as session:
        media = list(session.scalars(select(MediaFile)))
        message = session.scalar(select(Message))
    assert len(media) == 1
    assert media[0].media_type == "image"
    assert media[0].download_status == "pending"
    assert media[0].size_bytes == 2048
    assert "[语音]" in message.text_content
    assert len(media) == 1  # voice is never stored as downloadable media


async def test_recall_keeps_original_content_and_marks_message(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(_event())
    await collector.handle_event(_notice())

    with db.session() as session:
        message = session.scalar(select(Message))
        recall = session.scalar(select(RecallEvent))
        assert message.is_recalled is True
        assert message.text_content == "hello"
        assert recall is not None
        assert recall.original_message_content == "hello"
        assert recall.original_message_id == "m-1"

    # Duplicate notices must not create duplicate recall records.
    await collector.handle_event(_notice())
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(RecallEvent)) == 1


async def test_recall_of_unknown_message_fetches_original_from_napcat(db):
    create_group(db)
    when = beijing(2026, 10, 3, 9, 58)
    client = FakeNapCat(
        get_msg_response={
            "message_id": "m-unknown",
            "time": int(when.replace(tzinfo=timezone.utc).timestamp()),
            "sender": {"user_id": 20002, "card": "李四"},
            "message": [{"type": "text", "data": {"text": "被撤回的原文"}}],
            "raw_message": "被撤回的原文",
        }
    )
    collector = MessageCollector(db, client)
    await collector.handle_event(_notice(message_id="m-unknown"))
    with db.session() as session:
        recall = session.scalar(select(RecallEvent))
    assert recall is not None
    assert recall.original_message_content == "被撤回的原文"
    assert recall.sender_id == "20002"
    assert recall.sender_name == "李四"
    assert client.get_msg_calls == ["m-unknown"]


async def test_recall_without_original_stores_explicit_placeholder(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat(get_msg_response=None))
    await collector.handle_event(_notice(message_id="m-missing"))
    with db.session() as session:
        recall = session.scalar(select(RecallEvent))
    assert recall is not None
    assert recall.original_message_content == "原文不可获取"


async def test_recall_records_survive_plain_message_cleanup(db):
    create_group(db)
    collector = MessageCollector(db, FakeNapCat())
    await collector.handle_event(_event())
    await collector.handle_event(_notice())
    with db.session() as session:
        deleted = messages_repo.delete_expired_messages(
            session, beijing(2027, 1, 1, 0, 0)
        )
        assert deleted == 0
        assert session.scalar(select(func.count()).select_from(Message)) == 1
        assert session.scalar(select(func.count()).select_from(RecallEvent)) == 1
