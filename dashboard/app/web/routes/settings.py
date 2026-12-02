from __future__ import annotations

import asyncio
import base64
from decimal import Decimal, DecimalException, InvalidOperation
from hashlib import sha256
import json
from typing import Any
from zoneinfo import ZoneInfo
import zlib

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.datastructures import UploadFile

from app.core.exceptions import ValidationError
from app.database.repositories import system as system_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.media.downloader import ADDRESS_SKIPPED, DISABLED_SKIPPED, SIZE_SKIPPED, requeue_skipped
from app.services.config_service import DEFAULT_CONFIG, MB, MEDIA_ATTACHMENT_LABELS, ConfigService
from app.web import forms
from app.web.utils import DEFAULT_UI_SUBTITLE, UI_BRAND_KEY, audit, redirect, render

router = APIRouter()
MEDIA_DOWNLOAD_SETTINGS = {"media_auto_download_types", "media_max_file_bytes",
                           *(f"media_auto_download_{kind}" for kind in MEDIA_ATTACHMENT_LABELS)}
MAX_BRAND_LOGO_BYTES = 256 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"

CONFIG_GROUPS: list[tuple[str, list[str]]] = [
    (
        "常规与调度",
        [
            "default_timezone",
            "default_summary_period",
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


def _cloud_owned_keys() -> set[str]:
    keys = {key for title, fields in CONFIG_GROUPS if title in {"总结", "AI 浏览器"} for key in fields}
    return keys | {"default_summary_period", "summary_backfill_days"}


def _build_groups(values: dict[str, Any], excluded: set[str], *, cloud: bool = False) -> list[dict[str, Any]]:
    known: set[str] = set()
    groups: list[dict[str, Any]] = []
    for title, keys in CONFIG_GROUPS:
        items = []
        for key in keys:
            if key not in DEFAULT_CONFIG or key in excluded:
                continue
            known.add(key)
            default, description = DEFAULT_CONFIG[key]
            if cloud and key == "message_backfill_lookback_hours":
                description = "首次没有补采断点时最多回溯的小时数。已有断点时从断点续补。"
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
        if items:
            groups.append({"title": title, "items": items})
    leftovers = [
        key
        for key in DEFAULT_CONFIG
        if key not in known and key not in excluded and key != "last_retention_run"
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
    cloud = services.settings.cloud_mode
    media_policies = {}
    for kind in MEDIA_ATTACHMENT_LABELS:
        enabled, limit = config.media_download_policy(kind)
        media_policies[kind] = {"enabled": enabled, "max_mb": format(Decimal(limit) / MB, "f")}
    return render(
        request,
        "settings/index.html",
        user,
        {
            "groups": _build_groups(
                values, MEDIA_DOWNLOAD_SETTINGS | (_cloud_owned_keys() if cloud else set()), cloud=cloud
            ),
            "media_labels": MEDIA_ATTACHMENT_LABELS,
            "media_policies": media_policies,
            "summary_style": system_repo.summary_style(session, user.id),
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
                    services.oauth.client_id if cloud else services.settings.microsoft_client_id
                ),
                "microsoft_redirect_uri": services.settings.microsoft_redirect_uri,
                "scheduler_enabled": services.settings.enable_scheduler,
                "environment": services.settings.environment,
            },
            "last_retention_run": config.get_str("last_retention_run"),
            "quota": services.quota.status(),
        },
    )


@router.post("/settings/summary-style")
async def summary_style_save(session: SessionDep, user: CurrentUser, form: CsrfForm):
    action = form.get("action")
    raw = form.get("style")
    if action not in ("update", "import", "reset") or not isinstance(raw, str) or len(raw) > 1024:
        raise HTTPException(status_code=400, detail="无效的摘要样式请求")
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="无效的摘要样式") from None
    clean = system_repo.valid_summary_style(values)
    if not isinstance(values, dict) or len(clean) != len(values) or (not clean) != (action == "reset"):
        raise HTTPException(status_code=400, detail="摘要样式的颜色或字号无效")
    return {"style": system_repo.save_summary_style(session, user.id, clean, action=action)}


@router.post("/settings")
async def settings_save(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    config = ConfigService(session)
    current = config.all_public()
    updates: dict[str, Any] = {}
    excluded = _cloud_owned_keys() if services.settings.cloud_mode else set()
    try:
        for key, (default, _description) in DEFAULT_CONFIG.items():
            if (key == "last_retention_run" or key in excluded
                    or (key in MEDIA_DOWNLOAD_SETTINGS and (key != "media_max_file_bytes" or key not in form))):
                continue
            value = _parse_value(key, default, form)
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


@router.post("/settings/media-downloads")
async def media_download_settings(session: SessionDep, user: AdminUser, form: CsrfForm):
    try:
        kind = form.get("media_type")
        if not isinstance(kind, str) or kind not in MEDIA_ATTACHMENT_LABELS:
            raise ValidationError("请选择一种附件类型")
        raw = forms.required_text(form, "max_auto_download_mb", "最大自动下载大小", max_length=48)
        try:
            max_mb = Decimal(raw)
            size = max_mb * MB
            if not size.is_finite() or not 0 <= size <= 2**63 - 1:
                raise InvalidOperation
        except DecimalException as exc:
            raise ValidationError("请输入有效的自动下载大小（MB），0 表示关闭") from exc
        config = ConfigService(session)
        enabled, limit = form.get("enabled") == "1", int(size)
        was_enabled, old_limit = config.media_download_policy(kind)
        key = f"media_auto_download_{kind}"
        if (was_enabled, old_limit) != (enabled, limit):
            config.update({key: {"enabled": enabled, "max_bytes": limit}})
        retry_reasons = (ADDRESS_SKIPPED,)
        if not was_enabled or old_limit == 0:
            retry_reasons += (DISABLED_SKIPPED,)
        if limit > old_limit:
            retry_reasons += SIZE_SKIPPED
        requeued = requeue_skipped(session, kind, limit, retry_reasons) if enabled else 0
        if (was_enabled, old_limit) != (enabled, limit) or requeued:
            audit(session, user, "media_download_settings_update", object_type="system_config",
                  object_id=kind, details={"enabled": enabled, "max_bytes": limit, "requeued": requeued})
            session.commit()
    except ValidationError as exc:
        session.rollback()
        response = redirect("/settings", err=str(exc))
    else:
        message = f"{MEDIA_ATTACHMENT_LABELS[kind]}自动下载设置已保存"
        if requeued:
            message += f" · {requeued} 个附件已重新排队"
        response = redirect("/settings", msg=message)
    response.headers["location"] += "#media-storage"
    return response


def _valid_png_contents(image: bytes, width: int, height: int) -> bool:
    """Check chunk integrity and ensure the compressed pixel stream matches the header."""
    depth, color, compression, method, interlace = image[24:29]
    color_depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    if depth not in color_depths.get(color, ()) or compression or method or interlace not in (0, 1):
        return False
    pixels = bytearray()
    palette = False
    offset = len(PNG_SIGNATURE)
    while offset < len(image):
        if offset + 12 > len(image):
            return False
        size = int.from_bytes(image[offset:offset + 4], "big")
        end = offset + 12 + size
        if end > len(image) or zlib.crc32(image[offset + 4:end - 4]) != int.from_bytes(image[end - 4:end], "big"):
            return False
        kind = image[offset + 4:offset + 8]
        if kind == b"PLTE":
            palette = 0 < size <= 768 and size % 3 == 0
        elif kind == b"IDAT":
            pixels.extend(image[offset + 8:end - 4])
        elif kind == b"IEND" and end != len(image):
            return False
        offset = end
    if not pixels or (color == 3 and not palette):
        return False
    bits = depth * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = ((0, 0, 1, 1),) if not interlace else (
        (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
        (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
    )
    strides = []
    for x, y, dx, dy in passes:
        if width > x and height > y:
            columns = (width - x + dx - 1) // dx
            row_count = (height - y + dy - 1) // dy
            strides.extend([(columns * bits + 7) // 8 + 1] * row_count)
    expected = sum(strides)
    stream = zlib.decompressobj()
    try:
        raster = stream.decompress(pixels, expected + 1)
    except zlib.error:
        return False
    if not stream.eof or stream.unused_data or len(raster) != expected:
        return False
    offset = 0
    for stride in strides:
        if raster[offset] > 4:
            return False
        offset += stride
    return True


@router.get("/appearance/logo.png")
async def appearance_logo(session: SessionDep):
    stored = system_repo.get_config(session, UI_BRAND_KEY)
    logo = stored.get("logo_png") if isinstance(stored, dict) else None
    if not logo or not isinstance(logo, str):
        return redirect("/static/overview-mark.png")
    try:
        image = base64.b64decode(logo, validate=True)
    except ValueError:
        return redirect("/static/overview-mark.png")
    return Response(image, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@router.post("/settings/appearance")
async def save_appearance(session: SessionDep, user: AdminUser, form: CsrfForm):
    name = forms.raw(form, "brand_name")
    subtitle = forms.raw(form, "brand_subtitle")
    if not name or len(name) > 40 or len(subtitle) > 80:
        return redirect("/settings", err="主标题须填写 1 至 40 个字符，副标题最多 80 个字符")
    if subtitle == DEFAULT_UI_SUBTITLE:
        subtitle = None
    brand = {"name": name, "subtitle": subtitle}
    existing = system_repo.get_config(session, UI_BRAND_KEY)
    logo = existing.get("logo_png") if isinstance(existing, dict) else None
    version = existing.get("logo_version") if isinstance(existing, dict) else None
    upload = form.get("brand_logo")
    reset = form.get("reset_brand_logo") == "1"
    if isinstance(upload, UploadFile) and upload.filename:
        if reset:
            return redirect("/settings", err="请选择上传新标志或恢复默认标志")
        image = await upload.read(MAX_BRAND_LOGO_BYTES + 1)
        if len(image) > MAX_BRAND_LOGO_BYTES:
            return redirect("/settings", err="标志文件最多 256 KB")
        if (upload.content_type != "image/png" or len(image) < 57
                or not image.startswith(PNG_SIGNATURE + b"\x00\x00\x00\x0dIHDR")
                or not image.endswith(PNG_END)):
            return redirect("/settings", err="请选择有效的 PNG 图片")
        width = int.from_bytes(image[16:20], "big")
        height = int.from_bytes(image[20:24], "big")
        if not (1 <= width <= 512 and 1 <= height <= 512):
            return redirect("/settings", err="标志图片宽高均须在 1 至 512 像素之间")
        if not _valid_png_contents(image, width, height):
            return redirect("/settings", err="标志图片损坏，未保存")
        logo = base64.b64encode(image).decode("ascii")
        version = sha256(image).hexdigest()[:16]
    if logo and version and not reset:
        brand["logo_png"] = logo
        brand["logo_version"] = version
    if existing != brand:
        system_repo.set_config(session, UI_BRAND_KEY, brand, "界面主标题、副标题和标志")
        audit(session, user, "settings_appearance_update", object_type="system_config", object_id=UI_BRAND_KEY)
        session.commit()
    return redirect("/settings", msg="界面标识已保存")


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
