from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.database.models import MediaFile, Message, RecallEvent


def insert_message(session: Session, **values: Any) -> tuple[Message, bool]:
    """Insert once per (group_id, message_id); returns (message, created)."""
    existing = session.scalar(
        select(Message).where(
            Message.group_id == values["group_id"],
            Message.message_id == values["message_id"],
        )
    )
    if existing is not None:
        return existing, False
    message = Message(**values)
    try:
        with session.begin_nested():
            session.add(message)
    except IntegrityError:
        existing = session.scalar(
            select(Message).where(
                Message.group_id == values["group_id"],
                Message.message_id == values["message_id"],
            )
        )
        if existing is None:
            raise
        return existing, False
    return message, True


def get_message(session: Session, message_pk: int) -> Message | None:
    return session.get(Message, message_pk)


def find_message(session: Session, group_id: str, message_id: str) -> Message | None:
    return session.scalar(
        select(Message).where(
            Message.group_id == group_id, Message.message_id == message_id
        )
    )


def mark_recalled(
    session: Session, group_id: str, message_id: str
) -> Message | None:
    message = find_message(session, group_id, message_id)
    if message is not None:
        message.is_recalled = True
    return message


def period_messages(
    session: Session,
    group_id: str,
    start: datetime,
    end: datetime,
    *,
    include_self: bool = False,
) -> list[Message]:
    stmt = (
        select(Message)
        .where(
            Message.group_id == group_id,
            Message.message_time >= start,
            Message.message_time < end,
        )
        .order_by(Message.message_time, Message.id)
    )
    if not include_self:
        stmt = stmt.where(Message.is_self_message.is_(False))
    return list(session.scalars(stmt))


def count_period_messages(
    session: Session,
    group_id: str,
    start: datetime,
    end: datetime,
    *,
    include_self: bool = False,
) -> int:
    stmt = select(func.count()).select_from(Message).where(
        Message.group_id == group_id,
        Message.message_time >= start,
        Message.message_time < end,
    )
    if not include_self:
        stmt = stmt.where(Message.is_self_message.is_(False))
    return int(session.scalar(stmt) or 0)


def last_messages_in_period(
    session: Session,
    group_id: str,
    start: datetime,
    end: datetime,
    limit: int = 50,
    *,
    include_self: bool = False,
) -> list[Message]:
    stmt = (
        select(Message)
        .where(
            Message.group_id == group_id,
            Message.message_time >= start,
            Message.message_time < end,
        )
        .order_by(Message.message_time.desc(), Message.id.desc())
        .limit(limit)
    )
    if not include_self:
        stmt = stmt.where(Message.is_self_message.is_(False))
    rows = list(session.scalars(stmt))
    rows.reverse()
    return rows


def list_messages(
    session: Session,
    *,
    group_id: str | None = None,
    sender_id: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    keyword: str | None = None,
    message_type: str | None = None,
    recalled: bool | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[Message], int]:
    conditions = []
    if group_id:
        conditions.append(Message.group_id == group_id)
    if sender_id:
        conditions.append(Message.sender_id == sender_id)
    if start:
        conditions.append(Message.message_time >= start)
    if end:
        conditions.append(Message.message_time < end)
    if keyword:
        conditions.append(Message.text_content.contains(keyword))
    if message_type:
        conditions.append(Message.message_type == message_type)
    if recalled is not None:
        conditions.append(Message.is_recalled.is_(recalled))

    total = int(
        session.scalar(select(func.count()).select_from(Message).where(*conditions)) or 0
    )
    rows = list(
        session.scalars(
            select(Message)
            .where(*conditions)
            .order_by(Message.message_time.desc(), Message.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return rows, total


def insert_recall(
    session: Session,
    *,
    group_id: str,
    original_message_id: str,
    sender_id: str,
    sender_name: str,
    original_time: datetime | None,
    recall_time: datetime,
    original_message_content: str,
    original_raw_message: str,
) -> tuple[RecallEvent, bool]:
    existing = session.scalar(
        select(RecallEvent).where(
            RecallEvent.group_id == group_id,
            RecallEvent.original_message_id == original_message_id,
        )
    )
    if existing is not None:
        return existing, False
    event = RecallEvent(
        group_id=group_id,
        original_message_id=original_message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        original_time=original_time,
        recall_time=recall_time,
        original_message_content=original_message_content,
        original_raw_message=original_raw_message,
    )
    try:
        with session.begin_nested():
            session.add(event)
    except IntegrityError:
        existing = session.scalar(
            select(RecallEvent).where(
                RecallEvent.group_id == group_id,
                RecallEvent.original_message_id == original_message_id,
            )
        )
        if existing is None:
            raise
        return existing, False
    return event, True


def get_recall(session: Session, recall_pk: int) -> RecallEvent | None:
    return session.get(RecallEvent, recall_pk)


def list_recalls(
    session: Session, *, group_id: str | None = None, limit: int = 100, offset: int = 0
) -> tuple[list[RecallEvent], int]:
    conditions = []
    if group_id:
        conditions.append(RecallEvent.group_id == group_id)
    total = int(
        session.scalar(
            select(func.count()).select_from(RecallEvent).where(*conditions)
        )
        or 0
    )
    rows = list(
        session.scalars(
            select(RecallEvent)
            .where(*conditions)
            .order_by(RecallEvent.recall_time.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return rows, total


def add_media(session: Session, **values: Any) -> MediaFile:
    media = MediaFile(**values)
    session.add(media)
    return media


def pending_media(session: Session, limit: int = 20) -> list[MediaFile]:
    return list(
        session.scalars(
            select(MediaFile)
            .where(MediaFile.download_status == "pending")
            .order_by(MediaFile.id)
            .limit(limit)
        )
    )


def media_size_total(session: Session) -> int:
    return int(
        session.scalar(
            select(func.coalesce(func.sum(MediaFile.size_bytes), 0)).where(
                MediaFile.download_status == "downloaded"
            )
        )
        or 0
    )


def media_info_for_period(
    session: Session,
    group_id: str,
    start: datetime,
    end: datetime,
    *,
    include_self: bool = True,
) -> dict[str, Any]:
    stmt = (
        select(MediaFile)
        .where(
            MediaFile.group_id == group_id,
            MediaFile.message_time >= start,
            MediaFile.message_time < end,
        )
        .order_by(MediaFile.message_time, MediaFile.id)
    )
    if not include_self:
        stmt = stmt.where(
            ~select(Message.id)
            .where(
                Message.group_id == MediaFile.group_id,
                Message.message_id == MediaFile.message_id,
                Message.is_self_message.is_(True),
            )
            .exists()
        )
    rows = list(session.scalars(stmt))
    image_counts: dict[tuple[str, str], int] = defaultdict(int)
    video_counts: dict[tuple[str, str], int] = defaultdict(int)
    files: list[dict[str, Any]] = []
    for media in rows:
        key = (media.sender_id, media.sender_name)
        if media.media_type == "image":
            image_counts[key] += 1
        elif media.media_type == "video":
            video_counts[key] += 1
        elif media.media_type == "file":
            files.append(
                {
                    "sender_id": media.sender_id,
                    "sender_name": media.sender_name,
                    "name": media.original_filename,
                    "size_bytes": media.size_bytes,
                }
            )
    return {
        "images": [
            {"sender_id": sid, "sender_name": name, "count": count}
            for (sid, name), count in sorted(image_counts.items(), key=lambda x: x[0])
        ],
        "videos": [
            {"sender_id": sid, "sender_name": name, "count": count}
            for (sid, name), count in sorted(video_counts.items(), key=lambda x: x[0])
        ],
        "files": files,
    }


def media_summary_counts(session: Session, group_id: str, start: datetime, end: datetime) -> dict[str, int]:
    rows = session.execute(
        select(MediaFile.media_type, func.count())
        .where(
            MediaFile.group_id == group_id,
            MediaFile.message_time >= start,
            MediaFile.message_time < end,
        )
        .group_by(MediaFile.media_type)
    )
    result = {"image": 0, "video": 0, "file": 0, "voice": 0}
    for media_type, count in rows:
        result[str(media_type)] = int(count)
    return result


def mark_media_downloaded(
    session: Session,
    media: MediaFile,
    *,
    stored_filename: str,
    local_path: str,
    size_bytes: int,
    mime_type: str,
) -> None:
    media.stored_filename = stored_filename
    media.local_path = local_path
    media.size_bytes = size_bytes
    media.mime_type = mime_type
    media.download_status = "downloaded"
    media.download_error = ""
    media.downloaded_at = now_utc()


def mark_media_failed(session: Session, media: MediaFile, error: str) -> None:
    media.download_status = "failed"
    media.download_error = error[:2000]


def delete_expired_messages(session: Session, cutoff: datetime) -> int:
    """Delete old plain messages, never recall records or recalled originals."""
    rows = list(
        session.scalars(
            select(Message).where(
                Message.message_time < cutoff, Message.is_recalled.is_(False)
            )
        )
    )
    for message in rows:
        session.delete(message)
    return len(rows)
