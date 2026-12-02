from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.core.timezone import as_local, human_size


@dataclass(frozen=True)
class ChunkPlan:
    chunk_index: int
    messages: list[object]
    message_start_id: int
    message_end_id: int

    @property
    def message_count(self) -> int:
        return len(self.messages)


def chunk_messages(messages: list[object], size: int = 1000) -> list[ChunkPlan]:
    if size <= 0:
        raise ValueError("chunk size must be positive")
    chunks: list[ChunkPlan] = []
    for index, offset in enumerate(range(0, len(messages), size)):
        batch = messages[offset : offset + size]
        first = batch[0]
        last = batch[-1]
        chunks.append(
            ChunkPlan(
                chunk_index=index + 1,
                messages=batch,
                message_start_id=getattr(first, "id"),
                message_end_id=getattr(last, "id"),
            )
        )
    return chunks


def format_message_line(message: object) -> str:
    timestamp: datetime = getattr(message, "message_time")
    local = as_local(timestamp).strftime("%m-%d %H:%M")
    sender = getattr(message, "sender_name") or getattr(message, "sender_id") or "未知"
    sender_id = getattr(message, "sender_id") or ""
    text = (getattr(message, "text_content") or "").strip().replace("\n", " ")
    if getattr(message, "is_recalled", False):
        text = f"[已撤回] {text}"
    if not text:
        text = "[空消息]"
    return f"[{local}] {sender}({sender_id}): {text}"


def format_message_block(messages: list[object]) -> str:
    return "\n".join(format_message_line(message) for message in messages)


@dataclass
class ContextBundle:
    group_name: str
    period_start: datetime
    period_end: datetime
    messages: list[object]
    previous_summary: str
    previous_messages: list[object]
    categories: list[str]
    keywords: list[str]
    rules: list[str]
    prompt_content: str
    prompt_version_id: int | None
    chunk_summaries: list[str] = field(default_factory=list)


def format_media_detailed(media_info: dict[str, object] | None) -> str:
    if not media_info:
        return "本周期没有媒体内容。"
    images = media_info.get("images") or []
    videos = media_info.get("videos") or []
    files = media_info.get("files") or []
    total_images = sum(int(item.get("count", 0)) for item in images)  # type: ignore[arg-type]
    total_videos = sum(int(item.get("count", 0)) for item in videos)  # type: ignore[arg-type]
    total_files = len(files)
    if total_images + total_videos + total_files == 0:
        return "本周期没有媒体内容。"

    parts: list[str] = []
    parts.append(f"📷 图片 {total_images} 张")
    parts.append(f"🎬 视频 {total_videos} 个")
    parts.append(f"📄 文件 {total_files} 个")

    if images:
        parts.append("")
        parts.append("图片：")
        for item in images:
            parts.append(
                f"{item.get('sender_name') or item.get('sender_id')}："
                f"{item.get('count')}张"
            )
    if videos:
        parts.append("")
        parts.append("视频：")
        for item in videos:
            parts.append(
                f"{item.get('sender_name') or item.get('sender_id')}："
                f"{item.get('count')}个"
            )
    if files:
        parts.append("")
        parts.append("文件：")
        for item in files:
            parts.append(
                f"{item.get('sender_name') or item.get('sender_id')}："
                f"{item.get('name')}（{human_size(int(item.get('size_bytes') or 0))}）"
            )
    return "\n".join(parts)


def format_media_brief(media_info: dict[str, object] | None) -> str:
    if not media_info:
        return "图片 0 张，视频 0 个，文件 0 个"
    images = media_info.get("images") or []
    videos = media_info.get("videos") or []
    files = media_info.get("files") or []
    total_images = sum(int(item.get("count", 0)) for item in images)  # type: ignore[arg-type]
    total_videos = sum(int(item.get("count", 0)) for item in videos)  # type: ignore[arg-type]
    return f"图片 {total_images} 张，视频 {total_videos} 个，文件 {len(files)} 个"


def focus_points_by_category(
    focus_points: list[dict[str, object]],
) -> dict[str, list[dict[str, object]]]:
    grouped: dict[str, list[dict[str, object]]] = {}
    for point in focus_points:
        category = str(point.get("category") or "其他").strip() or "其他"
        grouped.setdefault(category, []).append(point)
    return grouped
