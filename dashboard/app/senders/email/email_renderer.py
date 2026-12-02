from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.core.timezone import (
    Period,
    as_utc_naive,
    human_size,
    local_zone,
)
from app.senders.email.digest_builder import EmailDigest, GroupDigest
from app.summarization.context_builder import focus_points_by_category


@dataclass
class RenderedEmail:
    subject: str
    body_html: str
    body_text: str


class _EmptyDict(dict):
    def __missing__(self, key: str) -> str:
        return ""


def _zone(name: str | None):
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return local_zone()


def _local(value: datetime, zone) -> datetime:
    return as_utc_naive(value).replace(tzinfo=dt_timezone.utc).astimezone(zone)


def _format_period(period: Period, zone) -> str:
    start_local = _local(period.start, zone)
    end_local = _local(period.end, zone) - timedelta(minutes=1)
    date_part = start_local.strftime("%Y-%m-%d")
    if start_local.date() == end_local.date():
        return f"{date_part} {start_local.strftime('%H:%M')}-{end_local.strftime('%H:%M')}"
    return (
        f"{start_local.strftime('%Y-%m-%d %H:%M')}-"
        f"{end_local.strftime('%Y-%m-%d %H:%M')}"
    )


def _period_display(period_start: datetime, period_end: datetime, zone) -> dict[str, str]:
    start_local = _local(period_start, zone)
    end_local = _local(period_end, zone) - timedelta(minutes=1)
    start_text = start_local.strftime("%Y-%m-%d %H:%M")
    if start_local.date() == end_local.date():
        end_text = end_local.strftime("%H:%M")
    else:
        end_text = end_local.strftime("%Y-%m-%d %H:%M")
    return {
        "period_start": start_text,
        "period_end": end_text,
        "period_range": f"{start_text}-{end_text}",
        "date": start_local.strftime("%Y-%m-%d"),
        "time": start_local.strftime("%H:%M"),
    }


def build_subject(digest: EmailDigest) -> str:
    values = _period_display(digest.period_start, digest.period_end, _zone(digest.timezone))
    values.update(
        {
            "total_messages": str(digest.total_messages),
            "active_group_count": str(digest.active_group_count),
            "subscription_name": digest.subscription_name,
        }
    )
    template = (digest.subject_template or "").strip()
    if not template:
        template = (
            "【QQ群总结】{total_messages}条消息｜{active_group_count}个有消息的群｜"
            "{period_start}-{period_end}"
        )
    try:
        subject = template.format_map(_EmptyDict(values))
    except (ValueError, IndexError):
        subject = (
            f"【QQ群总结】{digest.total_messages}条消息｜"
            f"{digest.active_group_count}个有消息的群｜{values['period_range']}"
        )
    subject = " ".join(subject.replace("\r", " ").replace("\n", " ").split())
    return subject[:500]


def _option(config: dict[str, Any], key: str, default: bool = True) -> bool:
    value = config.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def _int_option(config: dict[str, Any], key: str, default: int) -> int:
    try:
        return int(config.get(key, default))
    except (TypeError, ValueError):
        return default


def _paragraphs(text: str) -> list[str]:
    blocks = [block.strip() for block in (text or "").split("\n\n")]
    return [block for block in blocks if block]


def _media_totals(media_info: dict[str, Any]) -> tuple[int, int, int]:
    images = media_info.get("images") or []
    videos = media_info.get("videos") or []
    files = media_info.get("files") or []
    total_images = sum(int(item.get("count") or 0) for item in images)
    total_videos = sum(int(item.get("count") or 0) for item in videos)
    return total_images, total_videos, len(files)


def _media_text(media_info: dict[str, Any], *, show_senders: bool) -> list[str]:
    if not isinstance(media_info, dict) or not media_info:
        return ["本周期没有媒体内容。"]
    images = media_info.get("images") or []
    videos = media_info.get("videos") or []
    files = media_info.get("files") or []
    total_images, total_videos, total_files = _media_totals(media_info)
    if total_images + total_videos + total_files == 0:
        return ["本周期没有媒体内容。"]
    lines = [
        f"📷 图片 {total_images} 张",
        f"🎬 视频 {total_videos} 个",
        f"📄 文件 {total_files} 个",
    ]
    if show_senders and images:
        lines.append("")
        lines.append("图片：")
        for item in images:
            lines.append(f"{_sender(item)}：{item.get('count')}张")
    if show_senders and videos:
        lines.append("")
        lines.append("视频：")
        for item in videos:
            lines.append(f"{_sender(item)}：{item.get('count')}个")
    if files:
        lines.append("")
        lines.append("文件：")
        for item in files:
            size = human_size(int(item.get("size_bytes") or 0))
            if show_senders:
                lines.append(f"{_sender(item)}：{item.get('name')}（{size}）")
            else:
                lines.append(f"{item.get('name')}（{size}）")
    return lines


def _sender(item: dict[str, Any]) -> str:
    return str(item.get("sender_name") or item.get("sender_id") or "未知")


def _media_html(media_info: dict[str, Any], *, show_senders: bool) -> str:
    if not isinstance(media_info, dict) or not media_info:
        return "<p>本周期没有媒体内容。</p>"
    total_images, total_videos, total_files = _media_totals(media_info)
    if total_images + total_videos + total_files == 0:
        return "<p>本周期没有媒体内容。</p>"
    parts = [
        f"<p style=\"margin:0 0 6px;\">📷 图片 {total_images} 张</p>",
        f"<p style=\"margin:0 0 6px;\">🎬 视频 {total_videos} 个</p>",
        f"<p style=\"margin:0 0 6px;\">📄 文件 {total_files} 个</p>",
    ]

    def list_block(title: str, rows: list[str]) -> str:
        if not rows:
            return ""
        items = "".join(f"<li>{row}</li>" for row in rows)
        return (
            f"<p style=\"margin:10px 0 4px;font-weight:600;\">{html.escape(title)}</p>"
            f"<ul style=\"margin:0 0 8px 20px;padding:0;\">{items}</ul>"
        )

    if show_senders:
        images = media_info.get("images") or []
        videos = media_info.get("videos") or []
        parts.append(
            list_block(
                "图片",
                [
                    f"{html.escape(_sender(item))}：{int(item.get('count') or 0)}张"
                    for item in images
                ],
            )
        )
        parts.append(
            list_block(
                "视频",
                [
                    f"{html.escape(_sender(item))}：{int(item.get('count') or 0)}个"
                    for item in videos
                ],
            )
        )
    files = media_info.get("files") or []
    file_rows: list[str] = []
    for item in files:
        size = human_size(int(item.get("size_bytes") or 0))
        name = html.escape(str(item.get("name") or "未命名文件"))
        if show_senders:
            file_rows.append(f"{html.escape(_sender(item))}：{name}（{size}）")
        else:
            file_rows.append(f"{name}（{size}）")
    parts.append(list_block("文件", file_rows))
    return "".join(parts)


def _group_text(digest: GroupDigest, config: dict[str, Any], zone) -> list[str]:
    show_short = _option(config, "show_short_summary")
    show_long = _option(config, "show_long_summary")
    show_focus = _option(config, "show_focus_points")
    show_media = _option(config, "show_media")
    show_senders = _option(config, "show_senders")
    show_count = _option(config, "show_message_count")

    lines = [f"【群聊：{digest.group_name}】", ""]
    if show_count:
        lines.append(f"本周期消息数：{digest.message_count} 条")
        lines.append("")
    if digest.state == "empty":
        lines.append("本周期无消息。")
        return lines
    if digest.state == "pending":
        lines.append("总结正在进行中，本封邮件未包含该群的总结。")
        return lines
    if digest.state == "not_enabled":
        lines.append("本群未启用总结。")
        return lines
    if digest.state == "failed":
        lines.append("本周期总结失败。")
        for note in digest.failure_notes:
            lines.append(note)
        return lines

    for summary in digest.summaries:
        if len(digest.summaries) > 1:
            lines.append(
                _format_period(Period(summary.period_start, summary.period_end), zone)
            )
            lines.append("")
        if show_short and summary.short_summary.strip():
            lines.append("【短总结】")
            lines.append(summary.short_summary.strip())
            lines.append("")
        if show_long and summary.long_summary.strip():
            lines.append("【长总结】")
            lines.append(summary.long_summary.strip())
            lines.append("")
        if show_focus:
            lines.append("【我关注的事情】")
            grouped = focus_points_by_category(summary.focus_points_json or [])
            if not grouped:
                lines.append("暂无需要特别关注的事项。")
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
            lines.append("")
        if show_media:
            lines.append("【媒体】")
            lines.extend(_media_text(summary.media_info_json or {}, show_senders=show_senders))
            lines.append("")
        for note in digest.failure_notes:
            lines.append(f"注意：{note}")
            lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _group_html(digest: GroupDigest, config: dict[str, Any], zone) -> str:
    show_short = _option(config, "show_short_summary")
    show_long = _option(config, "show_long_summary")
    show_focus = _option(config, "show_focus_points")
    show_media = _option(config, "show_media")
    show_senders = _option(config, "show_senders")
    show_count = _option(config, "show_message_count")
    heading = _int_option(config, "heading_size", 20)
    spacing = _int_option(config, "paragraph_spacing", 12)

    parts: list[str] = [
        f"<h2 style=\"font-size:{max(14, heading)}px;margin:28px 0 8px;"
        f"border-bottom:1px solid #e5e7eb;padding-bottom:6px;\">"
        f"【群聊：{html.escape(digest.group_name)}】</h2>"
    ]
    if show_count:
        parts.append(
            f"<p style=\"margin:0 0 {spacing}px;color:#555;\">"
            f"本周期消息数：{digest.message_count} 条</p>"
        )
    if digest.state == "empty":
        parts.append("<p>本周期无消息。</p>")
        return "".join(parts)
    if digest.state == "pending":
        parts.append("<p>总结正在进行中，本封邮件未包含该群的总结。</p>")
        return "".join(parts)
    if digest.state == "not_enabled":
        parts.append("<p>本群未启用总结。</p>")
        return "".join(parts)
    if digest.state == "failed":
        parts.append(
            "<p style=\"color:#b91c1c;font-weight:600;\">本周期总结失败。</p>"
        )
        for note in digest.failure_notes:
            parts.append(f"<p style=\"color:#b91c1c;\">{html.escape(note)}</p>")
        return "".join(parts)

    sub_heading = max(13, heading - 4)
    for summary in digest.summaries:
        if len(digest.summaries) > 1:
            label = _format_period(
                Period(summary.period_start, summary.period_end), zone
            )
            parts.append(
                f"<p style=\"margin:14px 0 6px;color:#374151;font-weight:600;\">"
                f"{html.escape(label)}</p>"
            )
        if show_short and summary.short_summary.strip():
            parts.append(
                f"<h3 style=\"font-size:{sub_heading}px;margin:16px 0 6px;\">短总结</h3>"
            )
            parts.append(
                f"<p style=\"margin:0 0 {spacing}px;\">"
                f"{html.escape(summary.short_summary.strip()).replace(chr(10), '<br>')}</p>"
            )
        if show_long and summary.long_summary.strip():
            parts.append(
                f"<h3 style=\"font-size:{sub_heading}px;margin:16px 0 6px;\">长总结</h3>"
            )
            for block in _paragraphs(summary.long_summary):
                escaped = html.escape(block).replace("\n", "<br>")
                parts.append(f"<p style=\"margin:0 0 {spacing}px;\">{escaped}</p>")
        if show_focus:
            parts.append(
                f"<h3 style=\"font-size:{sub_heading}px;margin:16px 0 6px;\">"
                f"我关注的事情</h3>"
            )
            grouped = focus_points_by_category(summary.focus_points_json or [])
            if not grouped:
                parts.append("<p>暂无需要特别关注的事项。</p>")
            for category, points in grouped.items():
                parts.append(
                    f"<p style=\"margin:10px 0 4px;font-weight:600;\">"
                    f"{html.escape(category)}</p>"
                )
                items: list[str] = []
                for point in points:
                    title = str(point.get("title") or "").strip()
                    content = str(point.get("content") or "").strip()
                    importance = str(point.get("importance") or "")
                    prefix = "！" if importance == "high" else "•"
                    body = f"{title}：{content}" if title and content else (title or content)
                    items.append(f"<li>{html.escape(f'{prefix} {body}'.rstrip())}</li>")
                parts.append(
                    f"<ul style=\"margin:0 0 {spacing}px 20px;padding:0;\">"
                    f"{''.join(items)}</ul>"
                )
        if show_media:
            parts.append(
                f"<h3 style=\"font-size:{sub_heading}px;margin:16px 0 6px;\">媒体</h3>"
            )
            parts.append(_media_html(summary.media_info_json or {}, show_senders=show_senders))
        for note in digest.failure_notes:
            parts.append(f"<p style=\"color:#b45309;\">注意：{html.escape(note)}</p>")
    return "".join(parts)


def render_email(digest: EmailDigest) -> RenderedEmail:
    subject = build_subject(digest)
    config = digest.body_config if isinstance(digest.body_config, dict) else {}
    show_period = _option(config, "show_period")
    show_divider = _option(config, "divider")
    font_size = max(10, _int_option(config, "font_size", 14))
    heading_size = max(14, _int_option(config, "heading_size", 20))
    spacing = _int_option(config, "paragraph_spacing", 12)
    zone = _zone(digest.timezone)
    period_text = _period_display(digest.period_start, digest.period_end, zone)["period_range"]
    summary_line = (
        f"共 {digest.total_messages} 条消息，"
        f"{digest.active_group_count} 个群有消息。"
    )

    text_lines: list[str] = []
    if show_period:
        text_lines.append(f"周期：{period_text}")
        text_lines.append("")
    text_lines.append(summary_line)
    text_lines.append("")
    if not digest.groups:
        text_lines.append("该订阅尚未选择任何群。")
    elif digest.active_group_count == 0 and all(
        group.state == "empty" for group in digest.groups
    ):
        text_lines.append("本周期没有消息。")
    for group in digest.groups:
        text_lines.extend(_group_text(group, config, zone))
        text_lines.extend(["", "-" * 30, ""])
    for note in digest.notes:
        text_lines.append(f"注意：{note}")
        text_lines.append("")
    if digest.signature.strip():
        text_lines.append("--")
        text_lines.extend(digest.signature.strip().splitlines())
    body_text = "\n".join(text_lines).strip() + "\n"

    html_parts: list[str] = []
    if show_period:
        html_parts.append(
            f"<h1 style=\"font-size:{heading_size + 4}px;margin:0 0 8px;\">"
            f"{html.escape(period_text)}</h1>"
        )
    html_parts.append(
        f"<p style=\"margin:0 0 {spacing}px;color:#374151;\">"
        f"{html.escape(summary_line)}</p>"
    )
    if not digest.groups:
        html_parts.append("<p>该订阅尚未选择任何群。</p>")
    elif digest.active_group_count == 0 and all(
        group.state == "empty" for group in digest.groups
    ):
        html_parts.append("<p>本周期没有消息。</p>")
    for group in digest.groups:
        html_parts.append(_group_html(group, config, zone))
    for note in digest.notes:
        html_parts.append(
            f"<p style=\"color:#b45309;margin:{spacing}px 0;\">"
            f"注意：{html.escape(note)}</p>"
        )
    if digest.signature.strip():
        if show_divider:
            html_parts.append(
                "<hr style=\"border:none;border-top:1px solid #e5e7eb;margin:24px 0 12px;\">"
            )
        signature_html = html.escape(digest.signature.strip()).replace("\n", "<br>")
        html_parts.append(
            f"<p style=\"color:#6b7280;margin:0;white-space:normal;\">{signature_html}</p>"
        )
    body_html = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(subject)}</title></head>"
        f"<body style=\"margin:0;padding:24px;background:#f4f5f7;"
        f"font-family:'Microsoft YaHei','Segoe UI',Arial,sans-serif;"
        f"font-size:{font_size}px;line-height:1.6;color:#111827;\">"
        "<div style=\"max-width:760px;margin:0 auto;background:#ffffff;"
        "padding:28px;border-radius:8px;\">"
        + "".join(html_parts)
        + "</div></body></html>"
    )
    return RenderedEmail(subject=subject, body_html=body_html, body_text=body_text)
