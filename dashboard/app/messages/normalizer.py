from __future__ import annotations

from typing import Any

from app.napcat.message_parser import MediaDescriptor, NormalizedMessage


def message_row_values(message: NormalizedMessage) -> dict[str, Any]:
    return {
        "group_id": message.group_id,
        "message_id": message.message_id,
        "sender_id": message.sender_id,
        "sender_name": message.sender_name[:255],
        "message_time": message.message_time,
        "message_type": message.message_type,
        "text_content": message.text_content,
        "message_segments_json": message.segments,
        "reply_to_message_id": message.reply_to_message_id,
        "is_self_message": message.is_self_message,
        "is_recalled": False,
        "raw_json": message.raw_json,
    }


def media_row_values(
    message: NormalizedMessage, descriptor: MediaDescriptor
) -> dict[str, Any]:
    return {
        "group_id": message.group_id,
        "message_id": message.message_id,
        "sender_id": message.sender_id,
        "sender_name": message.sender_name[:255],
        "media_type": descriptor.media_type,
        "original_filename": descriptor.original_filename[:512],
        "source_reference": descriptor.source_reference,
        "size_bytes": descriptor.size_bytes,
        "download_status": "pending",
        "message_time": message.message_time,
    }
