from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.timezone import now_utc, parse_epoch
from app.database.database import Database
from app.database.models import RecallEvent
from app.database.repositories import groups as groups_repo
from app.database.repositories import messages as messages_repo
from app.messages.normalizer import media_row_values, message_row_values
from app.napcat.client import NapCatClient
from app.napcat.message_parser import (
    NormalizedMessage,
    RecallInfo,
    normalize_message,
    onebot_segments,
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
        self._snowluma = getattr(client, "snowluma", False)

    async def handle_event(self, event: dict[str, Any]) -> None:
        post_type = event.get("post_type")
        if post_type in {"message", "message_sent"}:
            await asyncio.to_thread(self._store_message, event)
        elif post_type == "notice":
            await self._handle_notice(event)

    def _store_message(self, event: dict[str, Any]) -> bool:
        self_id = str(event.get("self_id") or "")
        normalized = normalize_message(event, self_id, snowluma=self._snowluma)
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
        with self._db.session() as session:
            return self._store_history_rows(session, events)

    async def store_recovery_page(self, group_id: str, events: list[dict[str, Any]]) -> int | None:
        return await asyncio.to_thread(self._store_recovery_page, group_id, events)

    def _store_recovery_page(self, group_id: str, events: list[dict[str, Any]]) -> int | None:
        with self._db.session() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            group = groups_repo.get_group_by_qq(session, group_id)
            if group is None or not group.enabled:
                return None
            return self._store_history_rows(session, events)

    def _store_history_rows(self, session: Session, events: list[dict[str, Any]]) -> int:
        stored = 0
        for event in events:
            self_id = str(event.get("self_id") or "")
            normalized = normalize_message(event, self_id, snowluma=self._snowluma)
            if normalized is not None and normalized.group_id and self._store_normalized(session, normalized):
                stored += 1
        return stored

    def _store_normalized(
        self, session: Session, normalized: NormalizedMessage,
    ) -> bool:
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
        if self._snowluma:
            recall = session.scalar(select(RecallEvent).where(
                RecallEvent.group_id == normalized.group_id,
                RecallEvent.original_message_id == normalized.message_id,
            ))
            if recall is not None:
                message.is_recalled = True
                if not recall.original_raw_message:
                    recall.sender_id = message.sender_id
                    recall.sender_name = message.sender_name
                    recall.original_time = message.message_time
                    recall.original_message_content = message.text_content or "原文不可获取"
                    recall.original_raw_message = message.raw_json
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
        await self._handle_recall(info)

    async def _handle_recall(self, info: RecallInfo) -> None:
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
            if self._snowluma and data and (
                str(data.get("group_id") or info.group_id) != info.group_id
                or data.get("message_type") not in (None, "", "group")
                or str(data.get("message_id", info.message_id)) != info.message_id
            ):
                data = None
            if data:
                raw = json.dumps(data, ensure_ascii=False, default=str)
                sender = data.get("sender")
                if not isinstance(sender, dict):
                    sender = {}
                sender_id = str(sender.get("user_id") or data.get("user_id") or sender_id)
                sender_name = str(sender.get("card") or sender.get("nickname") or sender_name)
                if data.get("time"):
                    try:
                        original_time = parse_epoch(data["time"])
                    except (OverflowError, OSError, ValueError):
                        pass
                value = data.get("message")
                if self._snowluma or isinstance(value, list):
                    text, _reply, _media = parse_segments(
                        onebot_segments(value or data.get("raw_message"), decode_cq=self._snowluma),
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
