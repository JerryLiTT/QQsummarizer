from __future__ import annotations

import logging
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError, ValidationError
from app.core.health import public_health
from app.dependencies import LoginRequired
from app.lifespan import lifespan
from app.web.routes import (
    ai,
    auth,
    cloud,
    dashboard,
    email,
    groups,
    logs,
    messages,
    qq,
    settings as settings_routes,
    summaries,
    tasks,
    users,
)
from app.web.utils import WEB_DIR, page_response

logger = logging.getLogger(__name__)

DEFAULT_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'self'"
)
MAX_BODY_BYTES = 6 * 1024 * 1024


def _error_response(
    request: Request, status_code: int, title: str, message: str
):
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"error": title, "detail": message}, status_code=status_code
        )
    return page_response(
        request=request,
        name="error.html",
        context={
            "request": request,
            "status_code": status_code,
            "title": title,
            "message": message,
            "user": None,
        },
        status_code=status_code,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    app = FastAPI(
        title="QQSummarizer",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = resolved
    app.mount(
        "/static",
        StaticFiles(directory=str(WEB_DIR / "static")),
        name="static",
    )

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        if resolved.cloud_mode and request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if (request.headers.get("sec-fetch-site") == "cross-site"
                    or (origin and origin != f"https://{request.headers.get('host', '')}")):
                return _error_response(request, 403, "请求失败", "请在当前 QQSummarizer 控制台提交")
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_BODY_BYTES:
                    return _error_response(
                        request, 413, "请求过大", "请求体超过 6 MB 限制"
                    )
            except ValueError:
                pass
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin" if resolved.cloud_mode else "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        response.headers.setdefault("Content-Security-Policy", DEFAULT_CSP)
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault(
                "Cache-Control", "no-store, max-age=0"
            )
        return response

    @app.exception_handler(LoginRequired)
    async def login_required_handler(request: Request, exc: LoginRequired):
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"error": "unauthorized", "detail": "请先登录"}, status_code=401
            )
        params = urlencode({"next": exc.next_url})
        return RedirectResponse(url=f"/login?{params}", status_code=303)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        message = exc.detail if isinstance(exc.detail, str) else "请求无法完成"
        return _error_response(request, exc.status_code, "请求失败", message)

    @app.exception_handler(ValidationError)
    async def validation_handler(request: Request, exc: ValidationError):
        return _error_response(request, 400, "参数错误", str(exc))

    @app.exception_handler(ConfigurationError)
    async def configuration_handler(request: Request, exc: ConfigurationError):
        return _error_response(request, 400, "配置不完整", str(exc))

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception):
        logger.exception("未处理的请求异常: %s %s", request.method, request.url.path)
        return _error_response(
            request,
            500,
            "服务器错误",
            "服务器处理请求时出现异常，详细信息已写入日志。",
        )

    for router in (
        auth.router,
        dashboard.router,
        groups.router,
        messages.router,
        summaries.router,
        tasks.router,
        cloud.router if resolved.cloud_mode else ai.router,
        qq.router,
        email.router,
        settings_routes.router,
        users.router,
        logs.router,
    ):
        app.include_router(router)

    @app.get("/healthz")
    async def healthz(request: Request):
        services = getattr(request.app.state, "services", None)
        if services is None:
            return JSONResponse({"status": "starting"}, status_code=503)
        try:
            with services.db.session() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            logger.exception("健康检查数据库查询失败")
            return JSONResponse(
                {"status": "unhealthy", "database": False}, status_code=503
            )
        return JSONResponse(public_health())

    @app.get("/favicon.ico")
    async def favicon():
        return RedirectResponse(url="/static/favicon.svg", status_code=307)

    return app


app = create_app()
