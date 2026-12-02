from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.timezone import human_size, parse_epoch


@dataclass
class MediaDescriptor:
    media_type: str
    original_filename: str
    source_reference: str
    size_bytes: int


@dataclass
class NormalizedMessage:
    group_id: str
    message_id: str
    sender_id: str
    sender_name: str
    message_time: datetime
    message_type: str
    text_content: str
    segments: list[dict[str, Any]]
    reply_to_message_id: str | None
    is_self_message: bool
    raw_json: str
    media: list[MediaDescriptor] = field(default_factory=list)


def _segment_data(segment: dict[str, Any]) -> dict[str, Any]:
    data = segment.get("data")
    return data if isinstance(data, dict) else {}


def _segment_size(data: dict[str, Any]) -> int:
    for key in ("file_size", "size"):
        try:
            value = int(data.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0


def _source_reference(data: dict[str, Any]) -> str:
    reference = {
        "url": data.get("url") or "",
        "file": data.get("file") or "",
        "file_id": data.get("file_id") or data.get("fid") or "",
        "busid": data.get("busid") or "",
        "name": data.get("name") or data.get("file_name") or "",
    }
    return json.dumps(reference, ensure_ascii=False)


def fallback_message_id(
    group_id: str, sender_id: str, timestamp: datetime, raw_message: str
) -> str:
    digest = hashlib.sha1(
        f"{group_id}|{sender_id}|{timestamp.isoformat()}|{raw_message}".encode("utf-8")
    ).hexdigest()
    return f"fb-{digest[:24]}"


def parse_segments(
    segments: list[dict[str, Any]],
    *,
    self_id: str,
    group_id: str,
    sender_id: str,
    message_time: datetime,
    raw_message: str,
) -> tuple[str, str | None, list[MediaDescriptor]]:
    parts: list[str] = []
    reply_to: str | None = None
    media: list[MediaDescriptor] = []

    for segment in segments:
        segment_type = str(segment.get("type") or "")
        data = _segment_data(segment)
        if segment_type == "text":
            parts.append(str(data.get("text") or ""))
        elif segment_type == "at":
            name = data.get("name") or data.get("qq") or ""
            parts.append(f"@{name}")
        elif segment_type == "image":
            parts.append("[图片]")
            filename = str(data.get("filename") or data.get("file") or "image")
            media.append(
                MediaDescriptor(
                    media_type="image",
                    original_filename=filename,
                    source_reference=_source_reference(data),
                    size_bytes=_segment_size(data),
                )
            )
        elif segment_type in {"video", "mface"}:
            filename = str(data.get("name") or data.get("file") or "video")
            size = _segment_size(data)
            parts.append(f"[视频：{filename}，{human_size(size)}]")
            media.append(
                MediaDescriptor(
                    media_type="video",
                    original_filename=filename,
                    source_reference=_source_reference(data),
                    size_bytes=size,
                )
            )
        elif segment_type == "file":
            filename = str(data.get("name") or data.get("file") or "file")
            size = _segment_size(data)
            parts.append(f"[文件：{filename}，{human_size(size)}]")
            media.append(
                MediaDescriptor(
                    media_type="file",
                    original_filename=filename,
                    source_reference=_source_reference(data),
                    size_bytes=size,
                )
            )
        elif segment_type == "record":
            parts.append("[语音]")
        elif segment_type == "reply":
            reply_to = str(data.get("id") or "") or None
        elif segment_type == "face":
            continue
        elif segment_type == "json":
            parts.append("[卡片消息]")
        elif segment_type == "forward":
            parts.append("[转发消息]")
        else:
            parts.append(f"[{segment_type or '未知消息'}]")

    text = "".join(parts).strip()
    if not text:
        text = raw_message.strip()
    return text, reply_to, media


def normalize_message(event: dict[str, Any], self_id: str) -> NormalizedMessage | None:
    # NapCat reports messages sent by the service account as "message_sent";
    # they are stored (flagged as self) but excluded from summaries unless the
    # group opts in.
    if event.get("post_type") not in {"message", "message_sent"}:
        return None
    if event.get("message_type") != "group":
        return None
    group_id = str(event.get("group_id") or "")
    sender = event.get("sender") or {}
    sender_id = str(sender.get("user_id") or event.get("user_id") or "")
    sender_name = str(sender.get("card") or sender.get("nickname") or sender_id)
    message_time = parse_epoch(event.get("time"))
    segments = event.get("message")
    if isinstance(segments, str):
        segments = [{"type": "text", "data": {"text": segments}}]
    if not isinstance(segments, list):
        segments = []
    raw_message = str(event.get("raw_message") or "")
    message_id = str(event.get("message_id") or "")
    if not message_id:
        message_id = fallback_message_id(group_id, sender_id, message_time, raw_message)

    text, reply_to, media = parse_segments(
        segments,
        self_id=self_id,
        group_id=group_id,
        sender_id=sender_id,
        message_time=message_time,
        raw_message=raw_message,
    )
    is_self = bool(self_id) and sender_id == self_id
    return NormalizedMessage(
        group_id=group_id,
        message_id=message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        message_time=message_time,
        message_type="group",
        text_content=text,
        segments=segments,
        reply_to_message_id=reply_to,
        is_self_message=is_self,
        raw_json=json.dumps(event, ensure_ascii=False, default=str),
        media=media,
    )


@dataclass
class RecallInfo:
    group_id: str
    message_id: str
    sender_id: str
    sender_name: str
    recall_time: datetime
    operator_id: str


def parse_recall(event: dict[str, Any]) -> RecallInfo | None:
    if event.get("post_type") != "notice":
        return None
    notice_type = str(event.get("notice_type") or "")
    if notice_type not in {"group_recall", "group_recall_self"}:
        return None
    return RecallInfo(
        group_id=str(event.get("group_id") or ""),
        message_id=str(event.get("message_id") or ""),
        sender_id=str(event.get("user_id") or ""),
        sender_name="",
        recall_time=parse_epoch(event.get("time")),
        operator_id=str(event.get("operator_id") or ""),
    )
