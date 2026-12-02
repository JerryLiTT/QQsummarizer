from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
import mistune
from sqlalchemy.exc import SQLAlchemyError

from app.core.exceptions import ValidationError
from app.core.timezone import (
    Period,
    as_local,
    format_datetime_local,
    format_period_local,
    human_size,
    local_to_utc,
    parse_local_date,
)
from app.database.models import AuditEvent
from app.database.repositories import system as system_repo
from app.dependencies import AuthUser
from app.summarization.prompt_templates import DEFAULT_GROUP_PROMPT, QUICK_OPTIONS

WEB_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
UI_BRAND_KEY = "ui_brand"
DEFAULT_UI_NAME = "QQSummarizer"
DEFAULT_UI_SUBTITLE = "群聊总结管理后台"


class SummaryMarkdownRenderer(mistune.HTMLRenderer):
    def image(self, text: str, url: str, title: str | None = None) -> str:
        return text


_summary_markdown = mistune.create_markdown(
    renderer=SummaryMarkdownRenderer(escape=True), plugins=["table", "strikethrough"],
)
_inline_summary_item = re.compile(r"[ \t]+(?=(?:[2-9]|[1-9][0-9])\. \*\*)")


def summary_markdown(value: str) -> Markup:
    # Some archived model output placed every bold numbered item on one line.
    text = (value or "").strip("\n")
    if "\n" not in text and text.startswith("1. **"):
        text = _inline_summary_item.sub("\n", text)
    return Markup(_summary_markdown(text))

STATUS_LABELS = {
    "queued": "排队中",
    "running": "执行中",
    "success": "成功",
    "failed": "失败",
    "empty": "无消息",
    "retrying": "重试中",
    "retry": "重试中",
    "sending": "发送中",
    "sent": "已发送",
    "graph_accepted": "Graph 已接受",
    "pending": "待处理",
    "downloaded": "已下载",
    "skipped": "已跳过",
    "deleted": "已删除",
    "connected": "已连接",
    "needs_reauth": "需重新授权",
    "not_connected": "未连接",
    "not_configured": "未配置",
    "ok": "正常",
    "error": "异常",
    "unknown": "未检查",
    "needs_login": "需要登录",
    "disconnected": "未连接",
    "high": "高",
    "medium": "中",
    "low": "低",
}

_STATUS_CLASS = {
    "success": "ok",
    "sent": "ok",
    "graph_accepted": "ok",
    "downloaded": "ok",
    "connected": "ok",
    "ok": "ok",
    "empty": "muted",
    "skipped": "muted",
    "deleted": "muted",
    "not_connected": "muted",
    "not_configured": "muted",
    "unknown": "muted",
    "disconnected": "muted",
    "queued": "info",
    "pending": "info",
    "running": "info",
    "sending": "info",
    "retrying": "warn",
    "retry": "warn",
    "needs_reauth": "warn",
    "needs_login": "warn",
    "failed": "bad",
    "error": "bad",
    "high": "bad",
    "medium": "warn",
    "low": "muted",
}


def status_label(value: str | None) -> str:
    if not value:
        return "-"
    return STATUS_LABELS.get(value, value)


def status_class(value: str | None) -> str:
    if not value:
        return "muted"
    return _STATUS_CLASS.get(value, "info")


def _local_dt(value: datetime | None, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    return format_datetime_local(value, pattern)


def _period_text(start: datetime | None, end: datetime | None) -> str:
    if start is None or end is None:
        return "-"
    return format_period_local(Period(start, end))


def _size_text(value: int | None) -> str:
    return human_size(value)


def _iso_local(value: str | None, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    if not value:
        return "-"
    try:
        return format_datetime_local(datetime.fromisoformat(value), pattern)
    except (TypeError, ValueError):
        return "-"


def _ts_local(value: float | None, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    if not value:
        return "-"
    try:
        return format_datetime_local(datetime.fromtimestamp(value, tz=timezone.utc), pattern)
    except (TypeError, ValueError, OSError):
        return "-"


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


templates.env.filters["local_dt"] = _local_dt
templates.env.filters["local_date"] = lambda value: _local_dt(value, "%Y-%m-%d")
templates.env.filters["local_input"] = lambda value: _local_dt(value, "%Y-%m-%dT%H:%M")
templates.env.filters["iso_local"] = _iso_local
templates.env.filters["ts_local"] = _ts_local
templates.env.filters["period_text"] = _period_text
templates.env.filters["size_text"] = _size_text
templates.env.filters["json_text"] = _json_text
templates.env.filters["summary_markdown"] = summary_markdown
templates.env.globals["status_label"] = status_label
templates.env.globals["status_class"] = status_class
templates.env.globals["quick_options"] = QUICK_OPTIONS
templates.env.globals["default_prompt"] = DEFAULT_GROUP_PROMPT
def _ui_brand(request: Request) -> dict[str, str]:
    stored = None
    services = getattr(request.app.state, "services", None)
    if services is not None:
        try:
            with services.db.session() as session:
                stored = system_repo.get_config(session, UI_BRAND_KEY)
        except SQLAlchemyError:
            # Error pages still render when the database is unavailable.
            pass
    if not isinstance(stored, dict):
        stored = {}
    name, subtitle, logo_version = stored.get("name"), stored.get("subtitle"), stored.get("logo_version")
    if not isinstance(subtitle, str):
        subtitle = DEFAULT_UI_SUBTITLE
    return {
        "name": name if isinstance(name, str) and name else DEFAULT_UI_NAME,
        "subtitle": subtitle,
        "logo_src": "/appearance/logo.png?" + urlencode({"v": logo_version})
        if isinstance(logo_version, str) and logo_version else "",
    }


def page_response(*, request: Request, name: str, context: dict[str, Any], status_code: int = 200):
    return templates.TemplateResponse(
        request=request, name=name, context={**context, "ui_brand": _ui_brand(request)},
        status_code=status_code,
    )


def render(
    request: Request,
    template: str,
    user: AuthUser,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
):
    path = request.url.path
    active = "dashboard"
    for prefix, key in (
        ("/console/qq", "qq_console"),
        ("/groups", "groups"),
        ("/messages", "messages"),
        ("/recalls", "recalls"),
        ("/media", "media"),
        ("/summaries", "summaries"),
        ("/tasks", "tasks"),
        ("/ai", "ai"),
        ("/qq", "qq"),
        ("/email", "email"),
        ("/logs", "logs"),
        ("/settings", "settings"),
        ("/users", "users"),
    ):
        if path.startswith(prefix):
            active = key
            break
    data: dict[str, Any] = {
        "request": request,
        "user": user,
        "active": active,
        "app_name": "QQSummarizer",
        "cloud_mode": bool(getattr(getattr(request.app.state, "settings", None), "cloud_mode", False)),
    }
    if context:
        data.update(context)
    return page_response(
        request=request, name=template, context=data, status_code=status_code
    )


def redirect(url: str, *, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    params: dict[str, str] = {}
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    if params:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}{urlencode(params)}"
    return RedirectResponse(url=url, status_code=303)


def safe_next(value: str | None) -> str:
    decoded = unquote(value or "")
    if (value and value.startswith("/") and not decoded.startswith("//")
            and "\\" not in decoded and not any(ord(char) < 32 for char in decoded)):
        return value
    return "/"


def page_number(value: str | None, *, default: int = 1) -> int:
    try:
        number = int(value or default)
    except (TypeError, ValueError):
        return default
    return max(1, number)


def page_size(value: str | None, *, default: int = 50, maximum: int = 200) -> int:
    try:
        number = int(value or default)
    except (TypeError, ValueError):
        return default
    return max(1, min(maximum, number))


def page_window(total: int, page: int, size: int) -> tuple[int, int, int]:
    pages = max(1, (total + size - 1) // size)
    current = min(max(1, page), pages)
    return current, pages, (current - 1) * size


def local_range(
    request: Request,
) -> tuple[datetime | None, datetime | None, str, str]:
    start_text = (request.query_params.get("start") or "").strip()
    end_text = (request.query_params.get("end") or "").strip()
    start = None
    end = None
    if start_text:
        try:
            start = parse_local_date(start_text)
        except ValueError as exc:
            raise ValidationError("开始日期格式应为 YYYY-MM-DD") from exc
    if end_text:
        try:
            end = parse_local_date(end_text) + timedelta(days=1)
        except ValueError as exc:
            raise ValidationError("结束日期格式应为 YYYY-MM-DD") from exc
    return start, end, start_text, end_text


def parse_local_period(start_text: str, end_text: str) -> tuple[datetime, datetime]:
    try:
        start_local = datetime.strptime(start_text, "%Y-%m-%dT%H:%M")
        end_local = datetime.strptime(end_text, "%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise ValidationError("请填写完整的开始和结束时间") from exc
    start = local_to_utc(start_local)
    end = local_to_utc(end_local)
    if start >= end:
        raise ValidationError("开始时间必须早于结束时间")
    if end - start > timedelta(days=31):
        raise ValidationError("单个手动周期不能超过 31 天")
    return start, end


def audit(
    session,
    user: AuthUser | None,
    action: str,
    *,
    object_type: str = "",
    object_id: str | int = "",
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    actor = None
    if user is not None:
        actor = system_repo.get_user(session, user.id)
    return system_repo.add_audit(
        session,
        user=actor,
        action=action,
        object_type=object_type,
        object_id=object_id,
        details=details,
    )


def local_start_of_today() -> datetime:
    return local_to_utc(as_local(datetime.utcnow()).replace(hour=0, minute=0, second=0, microsecond=0))
