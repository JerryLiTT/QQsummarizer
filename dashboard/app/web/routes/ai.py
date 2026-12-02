from __future__ import annotations

from fastapi import APIRouter, Request

from app.core.exceptions import ProviderError, ProviderLoginRequired
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.services.config_service import ConfigService
from app.web import forms
from app.web.utils import audit, redirect, render

router = APIRouter()

PROVIDERS = {"deepseek", "doubao"}


@router.get("/ai")
async def ai_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    config = ConfigService(session)
    return render(
        request,
        "ai/index.html",
        user,
        {
            "status": services.providers.status(),
            "browser": services.browser,
            "config": {
                "deepseek_url": config.get_str("deepseek_url"),
                "doubao_url": config.get_str("doubao_url"),
                "deepseek_max_retries": config.get_int("deepseek_max_retries"),
                "doubao_max_retries": config.get_int("doubao_max_retries"),
                "max_browser_pages": config.get_int("max_browser_pages"),
                "page_timeout": config.get_int("ai_page_timeout_seconds"),
                "reply_timeout": config.get_int("ai_reply_timeout_seconds"),
            },
        },
    )


@router.post("/ai/{provider}/open-login")
async def open_login(
    request: Request,
    provider: str,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    if provider not in PROVIDERS:
        return redirect("/ai", err="未知的 AI Provider")
    try:
        url = await services.providers.open_login(provider)
    except Exception as exc:
        return redirect("/ai", err=f"打开登录窗口失败：{type(exc).__name__}: {exc}")
    audit(
        session,
        user,
        "ai_open_login",
        object_type="ai_provider",
        object_id=provider,
        details={"url": url},
    )
    session.commit()
    return redirect(
        "/ai",
        msg=f"已打开 {provider} 登录窗口，请在弹出窗口中手动登录，完成后点击“我已完成登录”。",
    )


@router.post("/ai/{provider}/check-login")
async def check_login(
    request: Request,
    provider: str,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    if provider not in PROVIDERS:
        return redirect("/ai", err="未知的 AI Provider")
    manual = forms.flag(form, "manual")
    try:
        ok = await services.providers.check_login(provider, manual=manual)
    except Exception as exc:
        return redirect("/ai", err=f"检查登录状态失败：{type(exc).__name__}: {exc}")
    audit(
        session,
        user,
        "ai_check_login",
        object_type="ai_provider",
        object_id=provider,
        details={"manual": manual, "ok": ok},
    )
    session.commit()
    if ok:
        return redirect("/ai", msg=f"{provider} 登录状态正常")
    return redirect(
        "/ai", err=f"{provider} 尚未登录或页面结构无法识别，请在浏览器窗口中完成登录后重试"
    )


@router.post("/ai/resume")
async def resume(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    services.providers.resume()
    audit(
        session,
        user,
        "ai_resume",
        object_type="ai",
        details={"paused_reason": ""},
    )
    session.commit()
    return redirect("/ai", msg="已恢复 AI 自动任务，请确认登录状态确实可用")


@router.post("/ai/browser/start")
async def browser_start(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        await services.browser.start()
    except Exception as exc:
        return redirect("/ai", err=f"浏览器启动失败：{services.browser.unavailable_reason or exc}")
    audit(session, user, "ai_browser_start", object_type="ai")
    session.commit()
    return redirect("/ai", msg="AI 浏览器已启动")


@router.post("/ai/test")
async def ai_test(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    provider = forms.raw(form, "provider")
    preferred = provider if provider in PROVIDERS else None
    try:
        result = await services.providers.complete(
            "请只回复两个字符：OK", preferred=preferred
        )
    except ProviderLoginRequired:
        return redirect("/ai", err="AI 需要登录，自动任务已暂停")
    except ProviderError as exc:
        return redirect("/ai", err=f"AI 连通性测试失败：{exc}")
    except Exception as exc:
        return redirect("/ai", err=f"AI 连通性测试异常：{type(exc).__name__}: {exc}")
    audit(
        session,
        user,
        "ai_test",
        object_type="ai_provider",
        object_id=result.provider,
        details={"duration_seconds": round(result.duration_seconds, 2)},
    )
    session.commit()
    return redirect(
        "/ai",
        msg=f"AI 连通性测试成功：{result.provider}，耗时 {result.duration_seconds:.1f} 秒",
    )
