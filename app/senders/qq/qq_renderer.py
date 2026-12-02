from __future__ import annotations

from typing import Any

from app.summarization.context_builder import (
    focus_points_by_category,
    format_media_brief,
)


def render_qq_summary(
    *,
    group_name: str,
    short_summary: str,
    focus_points: list[dict[str, Any]],
    media_info: dict[str, Any] | None,
) -> str:
    lines: list[str] = [f"【群聊：{group_name}】", "", "【短总结】", short_summary.strip(), ""]
    lines.append("【我关注的事情】")
    grouped = focus_points_by_category(focus_points)
    if not grouped:
        lines.append("暂无需要特别关注的事项。")
    else:
        for category, points in grouped.items():
            lines.append("")
            lines.append(f"【{category}】")
            for point in points:
                title = str(point.get("title") or "").strip()
                content = str(point.get("content") or "").strip()
                importance = str(point.get("importance") or "")
                prefix = "！" if importance == "high" else "•"
                body = f"{title}：{content}" if title and content else (title or content)
                lines.append(f"{prefix} {body}".rstrip())
    lines.extend(["", "【媒体】", format_media_brief(media_info)])
    return "\n".join(lines).strip()


def _hard_split(text: str, limit: int) -> list[str]:
    return [text[i : i + limit] for i in range(0, len(text), limit)]


def _split_at_limit(text: str, limit: int) -> list[str]:
    """Split on paragraph → line → character boundaries, never mid-codepoint."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for paragraph in text.split("\n\n"):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(paragraph) <= limit:
            current = paragraph
            continue
        for line in paragraph.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) <= limit:
                current = candidate
                continue
            if current:
                chunks.append(current)
                current = ""
            if len(line) <= limit:
                current = line
            else:
                pieces = _hard_split(line, limit)
                chunks.extend(pieces[:-1])
                current = pieces[-1]
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if chunk.strip()]


def split_qq_message(text: str, max_chars: int) -> list[str]:
    if max_chars < 100:
        max_chars = 100
    if len(text) <= max_chars:
        return [text]
    parts = _split_at_limit(text, max_chars - 20)
    if len(parts) == 1:
        return parts
    total = len(parts)
    while total < 1000:
        formatted = [
            f"{part}\n\n({index}/{total})" for index, part in enumerate(parts, start=1)
        ]
        if all(len(part) <= max_chars for part in formatted):
            return formatted
        parts = _split_at_limit(text, max_chars - 20 - len(f"({total}/{total})") - 2)
        if len(parts) <= 1:
            break
        total = len(parts)
    # Final guard: hard-split anything still too long.
    result: list[str] = []
    suffix_reserve = len(f"\n\n({total}/{total})")
    for part in parts:
        if len(part) + suffix_reserve <= max_chars:
            result.append(part)
        else:
            result.extend(_hard_split(part, max(50, max_chars - suffix_reserve)))
    return [f"{part}\n\n({index}/{len(result)})" for index, part in enumerate(result, start=1)]
