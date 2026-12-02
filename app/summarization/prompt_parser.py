from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import logging

logger = logging.getLogger(__name__)

MARKER_SHORT = "【短总结】"
MARKER_LONG = "【长总结】"
MARKER_FOCUS = "【我关注的事情】"
_ALL_MARKERS = re.compile(r"【\s*(短总结|长总结|我关注的事情)\s*】")
_IMPORTANCE_MAP = {
    "high": "high",
    "medium": "medium",
    "low": "low",
    "高": "high",
    "重要": "high",
    "紧急": "high",
    "中": "medium",
    "一般": "medium",
    "普通": "medium",
    "低": "low",
    "不重要": "low",
}


@dataclass
class ParsedSummary:
    short_summary: str
    long_summary: str
    focus_points: list[dict[str, Any]] = field(default_factory=list)
    missing_sections: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    focus_parse_failed: bool = False


def _extract_section(text: str, marker_name: str) -> str | None:
    match = re.search(rf"【\s*{re.escape(marker_name)}\s*】", text)
    if not match:
        return None
    rest = text[match.end() :]
    next_match = _ALL_MARKERS.search(rest)
    if next_match:
        rest = rest[: next_match.start()]
    return rest.strip()


def _strip_code_fence(value: str) -> str:
    value = value.strip()
    if value.startswith("```"):
        value = re.sub(r"^```[a-zA-Z]*\s*", "", value)
        value = re.sub(r"\s*```$", "", value)
    return value.strip()


def _normalize_importance(value: object) -> str:
    text = str(value or "").strip().lower()
    return _IMPORTANCE_MAP.get(text, "medium")


def _normalize_focus_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or "").strip()
    content = str(item.get("content") or "").strip()
    if not title and not content:
        return None
    category = str(item.get("category") or "其他").strip() or "其他"
    source_ids = item.get("source_message_ids") or []
    if not isinstance(source_ids, list):
        source_ids = []
    return {
        "category": category,
        "title": (title or content[:60]).strip(),
        "content": content or title,
        "importance": _normalize_importance(item.get("importance")),
        "source_message_ids": source_ids,
    }


def _parse_focus_json(value: str) -> list[dict[str, Any]] | None:
    cleaned = _strip_code_fence(value)
    if not cleaned:
        return []
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list):
        return None
    result = []
    for item in data:
        normalized = _normalize_focus_item(item)
        if normalized is not None:
            result.append(normalized)
    return result


def _parse_focus_line(line: str) -> dict[str, Any] | None:
    stripped = re.sub(r"^\s*(?:[-*•]|\d+[.、)])\s*", "", line).strip()
    if not stripped:
        return None
    if stripped in {"无", "暂无", "没有", "[]"}:
        return None

    key_values = dict(
        (match.group(1), match.group(2).strip())
        for match in re.finditer(
            r"(分类|category|标题|title|说明|内容|content|重要程度|importance)"
            r"\s*[:：]\s*([^；;|]+)",
            stripped,
            flags=re.IGNORECASE,
        )
    )
    if key_values:
        category = (
            key_values.get("分类")
            or key_values.get("category")
            or "其他"
        )
        title = key_values.get("标题") or key_values.get("title") or ""
        content = (
            key_values.get("说明")
            or key_values.get("内容")
            or key_values.get("content")
            or ""
        )
        importance = (
            key_values.get("重要程度")
            or key_values.get("importance")
            or "medium"
        )
        if not title and not content:
            return None
        return {
            "category": category.strip() or "其他",
            "title": (title or content[:60]).strip(),
            "content": content or title,
            "importance": _normalize_importance(importance),
            "source_message_ids": [],
        }

    if "|" in stripped:
        parts = [part.strip() for part in stripped.split("|")]
        while len(parts) < 4:
            parts.append("")
        return {
            "category": parts[0] or "其他",
            "title": parts[1] or parts[2][:60],
            "content": parts[2] or parts[1],
            "importance": _normalize_importance(parts[3]),
            "source_message_ids": [],
        }

    return {
        "category": "其他",
        "title": stripped[:80],
        "content": stripped,
        "importance": "medium",
        "source_message_ids": [],
    }


def _parse_focus_text(value: str) -> tuple[list[dict[str, Any]], bool]:
    cleaned = _strip_code_fence(value)
    if not cleaned:
        # A present but empty section is not a valid JSON array; ask the model
        # to correct it instead of silently accepting an incomplete answer.
        logger.warning("关注事项段落为空")
        return [], True
    if cleaned in {"无", "暂无", "没有"}:
        return [], False

    parsed = _parse_focus_json(cleaned)
    if parsed is not None:
        return parsed, False

    items: list[dict[str, Any]] = []
    for raw_line in cleaned.splitlines():
        item = _parse_focus_line(raw_line)
        if item is not None:
            items.append(item)
    if not items:
        logger.warning("无法解析关注事项段落: %s", cleaned[:200])
        return [], True
    return items, False


def parse_summary(text: str) -> ParsedSummary:
    short = _extract_section(text, "短总结")
    long = _extract_section(text, "长总结")
    focus = _extract_section(text, "我关注的事情")

    missing: list[str] = []
    if not short:
        missing.append(MARKER_SHORT)
    if not long:
        missing.append(MARKER_LONG)

    focus_points: list[dict[str, Any]] = []
    focus_failed = False
    if focus is None:
        missing.append(MARKER_FOCUS)
    else:
        focus_points, focus_failed = _parse_focus_text(focus)

    warnings: list[str] = []
    if focus_failed:
        warnings.append("关注事项格式无法解析，已保留为空列表")
    return ParsedSummary(
        short_summary=(short or "").strip(),
        long_summary=(long or "").strip(),
        focus_points=focus_points,
        missing_sections=missing,
        warnings=warnings,
        focus_parse_failed=focus_failed,
    )
