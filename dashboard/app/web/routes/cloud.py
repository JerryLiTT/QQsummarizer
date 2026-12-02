from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app.cloud_client import CloudClient, CloudError
from app.core.exceptions import ValidationError
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.napcat.client import NapCatError
from app.services.qq_screen_settings import (
    SCREEN_INTERVAL_MAX,
    SCREEN_INTERVAL_MIN,
    ScreenSettings,
    get_screen_settings,
    save_screen_settings,
)
from app.web import forms
from app.web.utils import audit, redirect, render


router = APIRouter()
QQ_ACTIONS = {"auto-login": "/act/auto-login", "login": "/act/login", "restart": "/refresh"}
MODEL_EFFORTS = {"minimal": "极低", "low": "低", "medium": "中", "high": "高", "xhigh": "极高"}
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
API_KEY = re.compile(r"[!-~]{1,2048}")


def client_for(services: ServicesDep) -> CloudClient:
    client = services.cloud_client
    if client is None:
        raise HTTPException(503, "QQ 控制服务尚未就绪")
    return client


def safe_origin(request: Request) -> bool:
    return request.headers.get("origin") == f"https://{request.headers.get('host', '')}"


def proxy_response(result) -> Response:
    headers = {"Cache-Control": "no-store"}
    for name in ("content-type", "www-authenticate"):
        if name in result.headers:
            headers[name] = result.headers[name]
    return Response(result.content, status_code=result.status_code, headers=headers)


def cloud_failed(error: CloudError) -> JSONResponse:
    return JSONResponse({"error": str(error)}, status_code=502)


@router.get("/console/qq")
async def qq_page(request: Request, user: AdminUser, session: SessionDep):
    return render(request, "cloud/qq.html", user, {
        "screen_settings": get_screen_settings(session),
        "screen_interval_min": SCREEN_INTERVAL_MIN,
        "screen_interval_max": SCREEN_INTERVAL_MAX,
    })


@router.get("/console/qq/data")
async def qq_data(user: AdminUser, services: ServicesDep, session: SessionDep, include_roster: bool = True):
    client = client_for(services)
    try:
        if not include_roster:
            return {"login": await qq_login_status(services), "screen": get_screen_settings(session)}
        login, roster = await asyncio.gather(
            qq_login_status(services),
            asyncio.to_thread(client.json, "GET", "/summary/roster"),
        )
        return {"login": login, "roster": roster, "screen": get_screen_settings(session)}
    except CloudError as error:
        return cloud_failed(error)


async def qq_login_status(services: ServicesDep):
    online = None
    if services.settings.enable_napcat:
        try:
            online = (await asyncio.wait_for(services.napcat.get_status(), timeout=2)).get("online")
        except (NapCatError, asyncio.TimeoutError):
            pass
    if online is True:
        return {"state": "logged_in"}
    try:
        login = await asyncio.wait_for(
            asyncio.to_thread(client_for(services).json, "GET", "/status.json"), timeout=4,
        )
    except (CloudError, asyncio.TimeoutError):
        return {"state": "offline" if online is False else "unknown"}
    if online is False and login.get("state") in (None, "unknown", "no_window", "logged_in"):
        return {**login, "state": "offline"}
    return login


@router.get("/api/qq-status")
async def qq_presence(user: AdminUser, services: ServicesDep):
    status = await qq_login_status(services)
    return {"state": status.get("state") or "unknown"}


@router.get("/console/qq/roster")
async def qq_roster(user: AdminUser, services: ServicesDep):
    try:
        return await asyncio.to_thread(client_for(services).json, "GET", "/summary/roster")
    except CloudError as error:
        return cloud_failed(error)


@router.get("/console/qq/screen")
async def qq_screen(user: AdminUser, services: ServicesDep, session: SessionDep):
    if not get_screen_settings(session)["enabled"]:
        return Response(status_code=204)
    try:
        result = await asyncio.to_thread(client_for(services).raw, "GET", "/screen.png")
    except CloudError as error:
        return cloud_failed(error)
    if result.is_success and not get_screen_settings(session)["enabled"]:
        return Response(status_code=204)
    return proxy_response(result)


@router.post("/console/qq/screen-settings")
async def qq_screen_settings(user: AdminUser, form: CsrfForm, session: SessionDep):
    enabled = form.get("enabled")
    if enabled not in ("true", "false"):
        return JSONResponse({"error": "请选择是否传输登录截图"}, status_code=400)
    try:
        seconds = int(str(form.get("interval_seconds", "")))
    except ValueError:
        seconds = 0
    if not SCREEN_INTERVAL_MIN <= seconds <= SCREEN_INTERVAL_MAX:
        return JSONResponse({
            "error": f"截图刷新间隔应为 {SCREEN_INTERVAL_MIN} 至 {SCREEN_INTERVAL_MAX} 的整数秒",
        }, status_code=400)
    settings: ScreenSettings = {"enabled": enabled == "true", "interval_seconds": seconds}
    save_screen_settings(session, settings)
    audit(session, user, "qq_screen_settings_update", object_type="system_config", details=settings)
    session.commit()
    return settings


@router.post("/console/qq/{action}")
async def qq_action(action: str, user: AdminUser, form: CsrfForm, services: ServicesDep):
    client = client_for(services)
    try:
        if action in QQ_ACTIONS:
            return await asyncio.to_thread(client.json, "GET", QQ_ACTIONS[action])
        if action == "roster-refresh":
            result = await asyncio.to_thread(client.json, "POST", "/summary/roster/refresh", payload={})
            if services.cloud_sync is not None:
                await services.cloud_sync.sync()
            return result
        if action == "roster-settings":
            try:
                minutes = int(str(form.get("interval_minutes", "")))
            except ValueError:
                return JSONResponse({"error": "刷新间隔应为整数分钟"}, status_code=400)
            return await asyncio.to_thread(
                client.json, "POST", "/summary/roster/settings",
                payload={"enabled": form.get("enabled") == "true", "interval_minutes": minutes},
            )
    except CloudError as error:
        return cloud_failed(error)
    raise HTTPException(404)


@router.get("/ai")
async def model_page(request: Request, user: CurrentUser, services: ServicesDep):
    model, error = {}, None
    path = services.settings.cloud_model_settings_path
    editable = False
    try:
        snapshot = await asyncio.to_thread(client_for(services).snapshot, limit=1)
        model = snapshot.get("model", {})
        model["enabled"] = snapshot.get("enabled")
        if model.get("interface") == "codex":
            saved = read_model_settings(path)
            model["name"] = saved.get("name", model.get("name"))
            model["reasoning_effort"] = saved.get("reasoning_effort", "low")
            model["custom_key"] = bool(saved.get("api_key"))
            editable = path is not None and path.parent.is_dir()
    except CloudError as exc:
        error = str(exc)
    return render(request, "cloud/ai.html", user, {
        "model": model, "cloud_error": error, "editable": editable, "efforts": MODEL_EFFORTS,
    })


def read_model_settings(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(values, dict):
            raise ValueError
        return values
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise CloudError("暂时无法读取服务器的模型设置") from None


def write_model_settings(path: Path, values: dict) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(values, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o640)
        temporary.replace(path)
        temporary = None
    except OSError:
        raise CloudError("暂时无法保存服务器的模型设置") from None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


@router.post("/ai/model-settings")
async def save_model_settings(user: AdminUser, form: CsrfForm, services: ServicesDep, session: SessionDep):
    try:
        path = services.settings.cloud_model_settings_path
        if path is None or not path.parent.is_dir():
            raise CloudError("服务器的模型设置尚未启用")
        name = forms.required_text(form, "name", "模型名称", max_length=128)
        effort = forms.raw(form, "reasoning_effort")
        api_key = forms.text(form, "api_key", "API Key", max_length=2048)
        if not MODEL_NAME.fullmatch(name) or effort not in MODEL_EFFORTS:
            raise ValidationError("请输入有效的模型名称和推理强度")
        if api_key and not API_KEY.fullmatch(api_key):
            raise ValidationError("API Key 含不支持的字符")
        snapshot = await asyncio.to_thread(client_for(services).snapshot, limit=1)
        if (snapshot.get("model") or {}).get("interface") != "codex":
            raise CloudError("当前摘要接入方式不支持此模型设置")
        values = {**read_model_settings(path), "name": name, "reasoning_effort": effort}
        if api_key:
            values["api_key"] = api_key
        write_model_settings(path, values)
        audit(session, user, "cloud_model_settings_update", object_type="cloud_model",
              details={"name": name, "reasoning_effort": effort, "key_replaced": bool(api_key)})
        session.commit()
    except (CloudError, ValidationError) as exc:
        return redirect("/ai", err=str(exc))
    return redirect("/ai", msg="模型设置已保存，下一次摘要运行时生效")


@router.get("/status.json")
@router.get("/screen.png")
@router.get("/summary/roster")
@router.get("/refresh")
@router.get("/act/{action}")
async def legacy_get(request: Request, services: ServicesDep, session: SessionDep, action: str | None = None):
    path = request.url.path
    if action is not None and action not in {"auto-login", "login"}:
        raise HTTPException(404)
    if path == "/refresh" or action is not None:
        if request.headers.get("sec-fetch-site", "") not in {"", "same-origin", "none"}:
            raise HTTPException(403, "请在 QQ 控制台执行操作")
        if "origin" in request.headers and not safe_origin(request):
            raise HTTPException(403, "请在 QQ 控制台执行操作")
    screenshot = path == "/screen.png"
    disabled = screenshot and not get_screen_settings(session)["enabled"]
    # The viewer applies its Basic Auth challenge to the roster route as well.
    upstream_path = "/summary/roster" if disabled else path
    try:
        result = await asyncio.to_thread(
            client_for(services).raw, "GET", upstream_path,
            administrator=False, authorization=request.headers.get("authorization"),
        )
        if result.is_success and screenshot and (disabled or not get_screen_settings(session)["enabled"]):
            return Response(status_code=204)
        return proxy_response(result)
    except CloudError as error:
        return cloud_failed(error)


@router.post("/summary/roster/{action}")
async def legacy_post(action: str, request: Request, services: ServicesDep):
    if action not in {"refresh", "settings"}:
        raise HTTPException(404)
    if not safe_origin(request):
        raise HTTPException(403, "请从当前 HTTPS 控制台提交")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "请求应为 JSON")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024:
            raise HTTPException(413, "请求过大")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(400, "请求格式有误") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求格式有误")
    try:
        result = await asyncio.to_thread(
            client_for(services).raw, "POST", request.url.path, payload=payload,
            administrator=False, authorization=request.headers.get("authorization"), origin=True,
        )
        return proxy_response(result)
    except CloudError as error:
        return cloud_failed(error)
