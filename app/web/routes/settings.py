from __future__ import annotations

import asyncio
import json
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request

from app.core.exceptions import ValidationError
from app.core.timezone import hhmm_to_minutes
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.services.config_service import DEFAULT_CONFIG, ConfigService
from app.web import forms
from app.web.utils import audit, redirect, render

router = APIRouter()

CONFIG_GROUPS: list[tuple[str, list[str]]] = [
    (
        "常规与调度",
        [
            "default_timezone",
            "default_summary_period",
            "default_daily_first_time",
            "summary_backfill_days",
            "scheduler_enabled",
        ],
    ),
    (
        "消息采集",
        [
            "message_backfill_enabled",
            "message_backfill_interval_minutes",
            "message_backfill_lookback_hours",
        ],
    ),
    (
        "总结",
        [
            "summary_max_retries",
            "summary_short_target_chars",
            "summary_long_max_chars",
        ],
    ),
    (
        "AI 浏览器",
        [
            "deepseek_url",
            "deepseek_max_retries",
            "deepseek_selectors",
            "doubao_url",
            "doubao_max_retries",
            "doubao_selectors",
            "max_browser_pages",
            "ai_page_timeout_seconds",
            "ai_reply_timeout_seconds",
            "ai_reply_stable_seconds",
            "ai_headless",
        ],
    ),
    (
        "QQ 发送",
        [
            "qq_global_enabled",
            "qq_default_recipient",
            "qq_message_max_length",
            "qq_max_retries",
            "admin_qq",
            "notify_failures",
        ],
    ),
    (
        "Email",
        [
            "email_global_enabled",
            "email_max_retries",
            "email_digest_period_minutes",
            "email_wait_for_summaries",
            "email_pending_grace_minutes",
            "email_retry_uncertain",
            "email_backfill_periods",
            "email_subject_template",
            "email_body_config",
        ],
    ),
    (
        "媒体与保留",
        [
            "media_quota_bytes",
            "media_cleanup_trigger_ratio",
            "media_cleanup_target_ratio",
            "media_max_file_bytes",
            "media_retention_months",
            "message_retention_months",
            "task_retention_months",
            "log_retention_months",
            "disk_min_free_bytes",
        ],
    ),
]


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, dict):
        return "dict"
    return "str"


def _display(value: Any, kind: str) -> str:
    if kind == "dict":
        return json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False, indent=2)
    if value is None:
        return ""
    return str(value)


def _build_groups(values: dict[str, Any]) -> list[dict[str, Any]]:
    known: set[str] = set()
    groups: list[dict[str, Any]] = []
    for title, keys in CONFIG_GROUPS:
        items = []
        for key in keys:
            if key not in DEFAULT_CONFIG:
                continue
            known.add(key)
            default, description = DEFAULT_CONFIG[key]
            kind = _kind(default)
            items.append(
                {
                    "key": key,
                    "description": description,
                    "kind": kind,
                    "value": values.get(key, default),
                    "display": _display(values.get(key, default), kind),
                }
            )
        groups.append({"title": title, "items": items})
    leftovers = [
        key
        for key in DEFAULT_CONFIG
        if key not in known and key != "last_retention_run"
    ]
    if leftovers:
        items = []
        for key in leftovers:
            default, description = DEFAULT_CONFIG[key]
            kind = _kind(default)
            items.append(
                {
                    "key": key,
                    "description": description,
                    "kind": kind,
                    "value": values.get(key, default),
                    "display": _display(values.get(key, default), kind),
                }
            )
        groups.append({"title": "其他", "items": items})
    return groups


def _parse_value(key: str, default: Any, form) -> Any:  # type: ignore[no-untyped-def]
    kind = _kind(default)
    raw = forms.raw(form, key)
    if kind == "bool":
        return forms.flag(form, key)
    if kind == "int":
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValidationError(f"{DEFAULT_CONFIG[key][1]}必须是整数") from exc
    if kind == "float":
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError as exc:
            raise ValidationError(f"{DEFAULT_CONFIG[key][1]}必须是数字") from exc
    if kind == "dict":
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"{DEFAULT_CONFIG[key][1]}必须是合法 JSON") from exc
        if not isinstance(parsed, dict):
            raise ValidationError(f"{DEFAULT_CONFIG[key][1]}必须是 JSON 对象")
        return parsed
    return raw


def _validate(key: str, value: Any) -> None:
    label = DEFAULT_CONFIG[key][1]
    if key == "default_timezone":
        try:
            ZoneInfo(str(value))
        except Exception as exc:
            raise ValidationError(f"无效的时区：{value}") from exc
    if key == "default_daily_first_time":
        try:
            hhmm_to_minutes(str(value))
        except (ValueError, TypeError) as exc:
            raise ValidationError(f"{label}格式应为 HH:MM") from exc
    if key in {
        "default_summary_period",
        "email_digest_period_minutes",
        "message_retention_months",
        "media_retention_months",
        "task_retention_months",
        "log_retention_months",
        "summary_short_target_chars",
        "summary_long_max_chars",
        "qq_message_max_length",
        "max_browser_pages",
        "ai_page_timeout_seconds",
        "ai_reply_timeout_seconds",
    } and int(value) < 1:
        raise ValidationError(f"{label}必须大于 0")
    if key in {
        "media_quota_bytes",
        "media_max_file_bytes",
        "disk_min_free_bytes",
        "email_pending_grace_minutes",
    } and int(value) < 0:
        raise ValidationError(f"{label}不能为负数")
    if key in {"media_cleanup_trigger_ratio", "media_cleanup_target_ratio"}:
        number = float(value)
        if not 0 < number <= 1:
            raise ValidationError(f"{label}必须在 0 到 1 之间")
    if key in {"qq_default_recipient", "admin_qq"} and value:
        if not str(value).isdigit():
            raise ValidationError(f"{label}必须是数字 QQ 号")
    if key in {"deepseek_url", "doubao_url"}:
        if not str(value).startswith(("http://", "https://")):
            raise ValidationError(f"{label}必须是 http(s) 地址")
    if key == "summary_backfill_days" and not 0 <= int(value) <= 365:
        raise ValidationError(f"{label}必须在 0 到 365 之间")
    if key == "email_backfill_periods" and int(value) < 1:
        raise ValidationError(f"{label}必须大于 0")


@router.get("/settings")
async def settings_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    config = ConfigService(session)
    values = config.all_public()
    return render(
        request,
        "settings/index.html",
        user,
        {
            "groups": _build_groups(values),
            "deployment": {
                "host": services.settings.host,
                "port": services.settings.port,
                "data_dir": str(services.settings.data_dir),
                "log_dir": str(services.settings.log_dir),
                "napcat_enabled": services.settings.enable_napcat,
                "napcat_ws_url": services.settings.napcat_ws_url,
                "napcat_token_configured": bool(
                    services.settings.napcat_access_token
                ),
                "microsoft_client_configured": bool(
                    services.settings.microsoft_client_id
                ),
                "microsoft_redirect_uri": services.settings.microsoft_redirect_uri,
                "scheduler_enabled": services.settings.enable_scheduler,
                "environment": services.settings.environment,
            },
            "last_retention_run": config.get_str("last_retention_run"),
            "quota": services.quota.status(),
        },
    )


@router.post("/settings")
async def settings_save(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    config = ConfigService(session)
    current = config.all_public()
    updates: dict[str, Any] = {}
    try:
        for key, (default, _description) in DEFAULT_CONFIG.items():
            if key == "last_retention_run":
                continue
            value = _parse_value(key, default, form)
            if key == "default_daily_first_time" and not str(value).strip():
                # The generic settings form may omit the field; keep the stored value.
                value = current.get(key) or default
            _validate(key, value)
            if current.get(key) != value:
                updates[key] = value
        trigger = updates.get(
            "media_cleanup_trigger_ratio", current.get("media_cleanup_trigger_ratio")
        )
        target = updates.get(
            "media_cleanup_target_ratio", current.get("media_cleanup_target_ratio")
        )
        if float(target) >= float(trigger):
            raise ValidationError("媒体清理目标比例必须小于触发比例")
        if updates:
            config.update(updates)
        audit(
            session,
            user,
            "settings_update",
            object_type="system_config",
            details={"changed_keys": sorted(updates.keys())},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/settings", err=str(exc))
    return redirect("/settings", msg=f"设置已保存，共修改 {len(updates)} 项")


@router.post("/settings/quota/enforce")
async def quota_enforce(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    result = await asyncio.to_thread(services.quota.enforce)
    audit(
        session,
        user,
        "media_quota_enforce",
        object_type="media",
        details={
            "deleted": result.get("deleted", 0),
            "freed_bytes": result.get("freed_bytes", 0),
            "reason": result.get("reason", ""),
        },
    )
    session.commit()
    return redirect(
        "/settings",
        msg=(
            f"媒体配额检查完成：删除 {result.get('deleted', 0)} 个文件，"
            f"释放 {result.get('freed_bytes', 0)} 字节"
        ),
    )


@router.post("/settings/retention/run")
async def retention_run(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    result = await services.retention.run()
    audit(
        session,
        user,
        "retention_manual_run",
        object_type="system",
        details={
            "deleted_messages": result.get("deleted_messages"),
            "deleted_media": result.get("deleted_media"),
            "deleted_tasks": result.get("deleted_tasks"),
        },
    )
    session.commit()
    return redirect(
        "/settings",
        msg=(
            "数据清理完成：消息 "
            f"{result.get('deleted_messages', 0)} 条，媒体 "
            f"{result.get('deleted_media', 0)} 个，任务 "
            f"{result.get('deleted_tasks', 0)} 条"
        ),
    )
