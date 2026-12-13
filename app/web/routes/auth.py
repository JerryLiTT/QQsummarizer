from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app.core.security import verify_password
from app.core.timezone import now_utc
from app.database.repositories import system as system_repo
from app.dependencies import CurrentUser, CsrfForm, OptionalUser, ServicesDep, SessionDep
from app.web.utils import redirect, render, safe_next, templates

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/login")
async def login_page(request: Request, user: OptionalUser, services: ServicesDep):
    if user is not None:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "request": request,
            "next_url": safe_next(request.query_params.get("next")),
            "username": "",
            "error": request.query_params.get("err") or "",
            "remember_days": services.settings.remember_me_ttl_days,
        },
    )


@router.post("/login")
async def login_submit(
    request: Request,
    session: SessionDep,
    services: ServicesDep,
):
    form = await request.form()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    next_url = safe_next(str(form.get("next") or "/"))
    remember = str(form.get("remember") or "").strip().lower() in {
        "1",
        "on",
        "true",
        "yes",
    }
    client_host = request.client.host if request.client else "unknown"
    throttle_key = f"{client_host}:{username.lower()}"

    def failure(message: str, status_code: int = 400):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "request": request,
                "next_url": next_url,
                "username": username,
                "error": message,
                "remember_days": services.settings.remember_me_ttl_days,
            },
            status_code=status_code,
        )

    if services.throttle.is_locked(throttle_key):
        return failure("登录失败次数过多，请 5 分钟后再试", 429)
    if not username or not password:
        return failure("请输入用户名和密码")

    user = system_repo.get_user_by_name(session, username)
    if user is None or not verify_password(password, user.password_hash):
        services.throttle.record_failure(throttle_key)
        system_repo.add_audit(
            session,
            user=None,
            action="login_failed",
            object_type="user",
            object_id=username,
            details={"ip": client_host},
        )
        session.commit()
        return failure("用户名或密码错误")
    if not user.enabled:
        services.throttle.record_failure(throttle_key)
        system_repo.add_audit(
            session,
            user=None,
            action="login_failed_disabled",
            object_type="user",
            object_id=username,
            details={"ip": client_host},
        )
        session.commit()
        return failure("该账号已被停用，请联系管理员")

    services.throttle.reset(throttle_key)
    ttl_seconds = (
        services.settings.remember_me_ttl_days * 24 * 3600
        if remember
        else services.settings.session_ttl_hours * 3600
    )
    token, _data = services.sessions.issue(
        user_id=user.id,
        username=user.username,
        role=user.role,
        session_version=user.session_version,
        ttl_seconds=ttl_seconds,
    )
    user.last_login_at = now_utc()
    system_repo.add_audit(
        session,
        user=user,
        action="login_success",
        object_type="user",
        object_id=user.id,
        details={"ip": client_host},
    )
    session.commit()

    bootstrap_file = services.bootstrap_password_file()
    if bootstrap_file.exists():
        try:
            content = bootstrap_file.read_text(encoding="utf-8", errors="ignore")
            if f"用户名: {user.username}" in content:
                bootstrap_file.unlink(missing_ok=True)
                logger.info("初始管理员密码文件已删除")
        except OSError:
            logger.warning("无法删除初始管理员密码文件，请手动处理")

    response = RedirectResponse(url=next_url, status_code=303)
    response.set_cookie(
        services.settings.session_cookie_name,
        token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=False,
        path="/",
    )
    return response


@router.post("/logout")
async def logout(
    request: Request,
    user: CurrentUser,
    form: CsrfForm,
    session: SessionDep,
    services: ServicesDep,
):
    system_repo.add_audit(
        session,
        user=system_repo.get_user(session, user.id),
        action="logout",
        object_type="user",
        object_id=user.id,
    )
    session.commit()
    response = RedirectResponse(url="/login?msg=logged_out", status_code=303)
    response.delete_cookie(services.settings.session_cookie_name, path="/")
    return response
