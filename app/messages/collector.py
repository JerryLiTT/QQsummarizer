from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.timezone import now_utc, parse_epoch
from app.database.database import Database
from app.database.models import Message
from app.database.repositories import groups as groups_repo
from app.database.repositories import messages as messages_repo
from app.messages.normalizer import media_row_values, message_row_values
from app.napcat.client import NapCatClient
from app.napcat.message_parser import (
    normalize_message,
    parse_recall,
    parse_segments,
)

logger = logging.getLogger(__name__)


class MessageCollector:
    """Turns OneBot events into durable messages, recalls and media descriptors.

    This layer never calls AI and never sends summaries. A failing media
    download or recall lookup must not prevent the message itself from being
    stored.
    """

    def __init__(self, db: Database, client: NapCatClient) -> None:
        self._db = db
        self._client = client

    async def handle_event(self, event: dict[str, Any]) -> None:
        post_type = event.get("post_type")
        if post_type in {"message", "message_sent"}:
            await asyncio.to_thread(self._store_message, event)
        elif post_type == "notice":
            await self._handle_notice(event)

    def _store_message(self, event: dict[str, Any]) -> bool:
        self_id = str(event.get("self_id") or "")
        normalized = normalize_message(event, self_id)
        if normalized is None or not normalized.group_id:
            return False
        with self._db.session() as session:
            return self._store_normalized(session, normalized)

    async def store_history_messages(self, events: list[dict[str, Any]]) -> int:
        """Store a page of OneBot history messages in one worker thread."""
        if not events:
            return 0
        return await asyncio.to_thread(self._store_messages, events)

    def _store_messages(self, events: list[dict[str, Any]]) -> int:
        stored = 0
        with self._db.session() as session:
            for event in events:
                self_id = str(event.get("self_id") or "")
                normalized = normalize_message(event, self_id)
                if normalized is None or not normalized.group_id:
                    continue
                if self._store_normalized(session, normalized):
                    stored += 1
        return stored

    def _store_normalized(self, session: Session, normalized) -> bool:  # type: ignore[no-untyped-def]
        group = groups_repo.get_group_by_qq(session, normalized.group_id)
        if group is None or not group.enabled:
            logger.debug(
                "忽略未启用群的消息: group_id=%s message_id=%s",
                normalized.group_id,
                normalized.message_id,
            )
            return False
        message, created = messages_repo.insert_message(
            session, **message_row_values(normalized)
        )
        if not created:
            return False
        for descriptor in normalized.media:
            messages_repo.add_media(
                session, **media_row_values(normalized, descriptor)
            )
        if (
            group.last_seen_message_at is None
            or normalized.message_time > group.last_seen_message_at
        ):
            group.last_seen_message_at = normalized.message_time
        return True

    async def _handle_notice(self, event: dict[str, Any]) -> None:
        info = parse_recall(event)
        if info is None or not info.group_id or not info.message_id:
            return
        await self._handle_recall(event, info)

    async def _handle_recall(self, event: dict[str, Any], info) -> None:  # type: ignore[no-untyped-def]
        with self._db.session() as session:
            group = groups_repo.get_group_by_qq(session, info.group_id)
            if group is None or not group.enabled:
                return
            existing = messages_repo.find_message(
                session, info.group_id, info.message_id
            )
            original_time = existing.message_time if existing else None
            sender_id = existing.sender_id if existing else info.sender_id
            sender_name = existing.sender_name if existing else ""
            content = existing.text_content if existing else ""
            raw = existing.raw_json if existing else ""
            found = existing is not None

        if not found:
            data = await self._client.get_msg(info.message_id)
            if data:
                raw = json.dumps(data, ensure_ascii=False, default=str)
                sender = data.get("sender") or {}
                sender_id = str(sender.get("user_id") or data.get("user_id") or sender_id)
                sender_name = str(sender.get("card") or sender.get("nickname") or sender_name)
                original_time = parse_epoch(data.get("time")) if data.get("time") else original_time
                segments = data.get("message")
                if isinstance(segments, list):
                    text, _reply, _media = parse_segments(
                        segments,
                        self_id="",
                        group_id=info.group_id,
                        sender_id=sender_id,
                        message_time=original_time or now_utc(),
                        raw_message=str(data.get("raw_message") or ""),
                    )
                    content = text
                elif isinstance(data.get("raw_message"), str):
                    content = data["raw_message"]

        if not content:
            content = "原文不可获取"

        with self._db.session() as session:
            messages_repo.insert_recall(
                session,
                group_id=info.group_id,
                original_message_id=info.message_id,
                sender_id=sender_id,
                sender_name=sender_name,
                original_time=original_time,
                recall_time=info.recall_time,
                original_message_content=content,
                original_raw_message=raw,
            )
            messages_repo.mark_recalled(session, info.group_id, info.message_id)
