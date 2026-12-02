from __future__ import annotations

import asyncio
import json
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.core.exceptions import (
    AuthExpired,
    ConfigurationError,
    SendFailed,
    ValidationError,
)
from app.core.timezone import Period, now_utc, period_for
from app.database.models import (
    EmailAccount,
    EmailRecipient,
    EmailSendTask,
    EmailSubscription,
    Group,
)
from app.database.repositories import emails as email_repo
from app.database.repositories import groups as group_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.senders.email.subscription_service import (
    normalize_email,
    subscription_detail,
    validate_email,
)
from app.services.config_service import ConfigService
from app.web import forms
from app.web.utils import (
    audit,
    page_number,
    page_size,
    page_window,
    parse_local_period,
    redirect,
    render,
)

router = APIRouter()

EMAIL_PREVIEW_CSP = (
    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'"
)


def _address_type_map(session) -> dict[str, int]:  # type: ignore[no-untyped-def]
    return {
        normalize_email(recipient.email_address): recipient.id
        for recipient in email_repo.list_recipients(session)
    }


def _apply_subscription(
    session,
    subscription: EmailSubscription,
    form,
    user,
) -> None:  # type: ignore[no-untyped-def]
    name = forms.required_text(form, "name", "订阅名称", max_length=255)
    subject_template = forms.text(
        form, "subject_template", "邮件主题模板", default="", max_length=512
    )
    body_raw = forms.raw(form, "body_config_json")
    body_config: dict = {}
    if body_raw:
        try:
            parsed = json.loads(body_raw)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"正文显示设置不是合法 JSON：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("正文显示设置必须是 JSON 对象")
        body_config = parsed
    enabled = forms.flag(form, "enabled")
    group_ids = [
        group_id
        for group_id in form.getlist("group_ids")
        if isinstance(group_id, str) and group_id
    ]
    valid_groups = {
        group.group_id
        for group in session.scalars(
            select(Group).where(Group.group_id.in_(group_ids))
        )
    } if group_ids else set()
    selected_groups = [group_id for group_id in group_ids if group_id in valid_groups]

    recipient_map = _address_type_map(session)
    addresses: list[dict[str, object]] = []
    for kind in ("to", "cc", "bcc"):
        for address in forms.addresses(form, kind):
            normalized = validate_email(address)
            addresses.append(
                {
                    "address_type": kind,
                    "email_address": normalized,
                    "recipient_id": recipient_map.get(normalized),
                }
            )
    to_count = sum(1 for item in addresses if item["address_type"] == "to")
    if not to_count:
        raise ValidationError("每个订阅至少需要一个 To 收件人")
    if enabled and not selected_groups:
        raise ValidationError("启用的订阅至少需要选择一个群")

    subscription.name = name
    subscription.enabled = enabled
    subscription.subject_template = subject_template
    subscription.body_config_json = body_config
    email_repo.set_groups(session, subscription.id, selected_groups)
    email_repo.set_addresses(session, subscription.id, addresses)


@router.get("/email")
async def email_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    account = email_repo.get_account(session)
    if account is None:
        account = EmailAccount()
    recipients = email_repo.list_recipients(session)
    subscriptions = email_repo.list_subscriptions(session)
    subscription_rows = [
        subscription_detail(session, subscription) for subscription in subscriptions
    ]
    subscription_map = {row["id"]: row["name"] for row in subscription_rows}
    tasks, task_total = services.email.list_tasks(limit=20)
    config = ConfigService(session)
    digest_minutes = config.get_int("email_digest_period_minutes")
    current_period = period_for(now_utc(), digest_minutes)
    last_period = Period(
        current_period.start - (current_period.end - current_period.start),
        current_period.start,
    )
    return render(
        request,
        "email/index.html",
        user,
        {
            "account": account,
            "oauth_status": services.oauth.token_status(),
            "outlook_client_id": services.oauth.client_id if services.settings.cloud_mode and user.is_admin else "",
            "outlook_device": services.oauth.display(user.id) if services.settings.cloud_mode and user.is_admin else None,
            "recipients": recipients,
            "subscription_rows": subscription_rows,
            "tasks": tasks,
            "task_total": task_total,
            "subscription_map": subscription_map,
            "config": {
                "global_enabled": config.get_bool("email_global_enabled"),
                "digest_minutes": digest_minutes,
                "wait_for_summaries": config.get_bool("email_wait_for_summaries"),
                "pending_grace_minutes": config.get_int(
                    "email_pending_grace_minutes"
                ),
                "retry_uncertain": config.get_bool("email_retry_uncertain"),
                "backfill_periods": config.get_int("email_backfill_periods"),
                "max_retries": config.get_int("email_max_retries"),
                "subject_template": config.get_str("email_subject_template"),
                "body_config": config.get("email_body_config") or {},
                "groups": group_repo.list_groups(session),
            },
            "default_period": last_period,
        },
    )


@router.post("/email/account")
async def account_update(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    account = email_repo.ensure_account(session)
    try:
        display_name = forms.text(
            form, "display_name", "发件人显示名", default="", max_length=255
        )
        signature = forms.text(
            form, "signature", "签名", default="", max_length=4000
        )
        reply_to = forms.text(form, "reply_to", "Reply-To", default="", max_length=255)
        if reply_to:
            reply_to = validate_email(reply_to)
        timezone_name = forms.required_text(
            form, "timezone", "时区", max_length=64
        )
        try:
            ZoneInfo(timezone_name)
        except Exception as exc:
            raise ValidationError(f"无效的时区：{timezone_name}") from exc
        old = {
            "display_name": account.display_name,
            "reply_to": account.reply_to,
            "timezone": account.timezone,
            "enabled": account.enabled,
        }
        account.display_name = display_name
        account.signature = signature
        account.reply_to = reply_to
        account.timezone = timezone_name
        account.enabled = forms.flag(form, "enabled")
        audit(
            session,
            user,
            "email_account_update",
            object_type="email_account",
            object_id=account.id,
            details={
                "old": old,
                "new": {
                    "display_name": account.display_name,
                    "reply_to": account.reply_to,
                    "timezone": account.timezone,
                    "enabled": account.enabled,
                },
            },
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/email", err=str(exc))
    return redirect("/email", msg="邮件账户设置已保存")


@router.post("/email/oauth/connect")
async def oauth_connect(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    if services.settings.cloud_mode:
        try:
            await services.oauth.begin_device(user.id)
        except ConfigurationError as exc:
            return redirect("/email", err=str(exc))
        audit(session, user, "email_device_authorization_requested", object_type="email_account")
        session.commit()
        return redirect("/email")
    try:
        token = await asyncio.wait_for(
            asyncio.to_thread(services.oauth.acquire_interactive), timeout=300
        )
        info = await services.oauth.finalize_connection(token)
    except asyncio.TimeoutError:
        return redirect("/email", err="Outlook 授权超时，请重新点击授权并在浏览器中完成登录")
    except ConfigurationError as exc:
        return redirect("/email", err=str(exc))
    except Exception as exc:
        return redirect("/email", err=f"Outlook 授权失败：{type(exc).__name__}: {exc}")
    audit(
        session,
        user,
        "email_oauth_connect",
        object_type="email_account",
        details={"email_address": info.get("email_address", "")},
    )
    session.commit()
    return redirect(
        "/email",
        msg=f"Outlook 已连接：{info.get('email_address') or '未知账户'}",
    )


@router.post("/email/oauth/client")
async def oauth_client_update(
    session: SessionDep, user: AdminUser, form: CsrfForm, services: ServicesDep,
):
    if not services.settings.cloud_mode:
        return redirect("/email", err="在桌面配置文件中设置 Microsoft 客户端 ID")
    try:
        value = forms.required_text(form, "client_id", "Microsoft 应用 ID", max_length=36)
        services.oauth.configure(value)
    except (ConfigurationError, ValidationError) as exc:
        return redirect("/email", err=str(exc))
    audit(session, user, "email_oauth_client_update", object_type="email_account")
    session.commit()
    return redirect("/email", msg="Microsoft 应用 ID 已保存")


@router.post("/email/oauth/disconnect")
async def oauth_disconnect(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    services.oauth.disconnect()
    audit(session, user, "email_oauth_disconnect", object_type="email_account")
    session.commit()
    return redirect("/email", msg="Outlook 授权已断开，Token 缓存已清除")


@router.post("/email/oauth/verify")
async def oauth_verify(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    ok = await services.oauth.verify()
    audit(
        session,
        user,
        "email_oauth_verify",
        object_type="email_account",
        details={"ok": ok},
    )
    session.commit()
    if ok:
        return redirect("/email", msg="Outlook 授权验证成功")
    return redirect("/email", err="Outlook 授权不可用，请重新连接")


@router.post("/email/test")
async def email_test(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        recipient = validate_email(forms.required_text(form, "recipient", "测试收件人"))
        await services.email.send_test(recipient)
    except (ValidationError, ConfigurationError, AuthExpired, SendFailed) as exc:
        return redirect("/email", err=f"测试邮件发送失败：{exc}")
    except Exception as exc:
        return redirect("/email", err=f"测试邮件发送失败：{type(exc).__name__}: {exc}")
    audit(
        session,
        user,
        "email_test_send",
        object_type="email_account",
        details={"recipient": recipient},
    )
    session.commit()
    return redirect(
        "/email",
        msg="测试邮件已被 Graph 接受。注意：Graph 接受不代表已投递到收件箱。",
    )


@router.post("/email/recipients")
async def recipient_add(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    try:
        address = validate_email(
            forms.required_text(form, "email_address", "邮箱地址", max_length=255)
        )
        display_name = forms.text(
            form, "display_name", "显示名", default="", max_length=255
        )
        exists = session.scalar(
            select(EmailRecipient).where(
                EmailRecipient.email_address == address
            )
        )
        if exists is not None:
            raise ValidationError("该邮箱地址已存在")
        recipient = EmailRecipient(
            display_name=display_name, email_address=address, enabled=True
        )
        session.add(recipient)
        session.flush()
        audit(
            session,
            user,
            "email_recipient_add",
            object_type="email_recipient",
            object_id=recipient.id,
            details={"email_address": address},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/email", err=str(exc))
    return redirect("/email", msg="收件人已添加")


@router.post("/email/recipients/{recipient_id}")
async def recipient_update(
    request: Request,
    recipient_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    recipient = email_repo.get_recipient(session, recipient_id)
    if recipient is None:
        return redirect("/email", err="收件人不存在")
    try:
        address = validate_email(
            forms.required_text(form, "email_address", "邮箱地址", max_length=255)
        )
        display_name = forms.text(
            form, "display_name", "显示名", default="", max_length=255
        )
        recipient.display_name = display_name
        recipient.email_address = address
        recipient.enabled = forms.flag(form, "enabled")
        audit(
            session,
            user,
            "email_recipient_update",
            object_type="email_recipient",
            object_id=recipient.id,
            details={"email_address": address, "enabled": recipient.enabled},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/email", err=str(exc))
    return redirect("/email", msg="收件人已更新")


@router.post("/email/recipients/{recipient_id}/toggle")
async def recipient_toggle(
    request: Request,
    recipient_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    recipient = email_repo.get_recipient(session, recipient_id)
    if recipient is None:
        return redirect("/email", err="收件人不存在")
    recipient.enabled = not recipient.enabled
    audit(
        session,
        user,
        "email_recipient_toggle",
        object_type="email_recipient",
        object_id=recipient.id,
        details={"enabled": recipient.enabled},
    )
    session.commit()
    return redirect("/email", msg="收件人状态已更新")


@router.post("/email/recipients/{recipient_id}/delete")
async def recipient_delete(
    request: Request,
    recipient_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    recipient = email_repo.get_recipient(session, recipient_id)
    if recipient is None:
        return redirect("/email", err="收件人不存在")
    address = recipient.email_address
    for subscription in email_repo.list_subscriptions(session):
        for row in email_repo.subscription_addresses(session, subscription.id):
            if row.recipient_id == recipient.id:
                row.recipient_id = None
    session.delete(recipient)
    audit(
        session,
        user,
        "email_recipient_delete",
        object_type="email_recipient",
        object_id=recipient_id,
        details={"email_address": address},
    )
    session.commit()
    return redirect("/email", msg="地址簿条目已删除，已订阅地址保持不变")


@router.post("/email/subscriptions")
async def subscription_create(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    subscription = EmailSubscription(name="", enabled=False)
    session.add(subscription)
    try:
        session.flush()
        _apply_subscription(session, subscription, form, user)
        audit(
            session,
            user,
            "email_subscription_create",
            object_type="email_subscription",
            object_id=subscription.id,
            details={"name": subscription.name},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/email", err=str(exc))
    return redirect(f"/email/subscriptions/{subscription.id}", msg="邮件订阅已创建")


@router.get("/email/subscriptions/{subscription_id}")
async def subscription_detail_page(
    request: Request,
    subscription_id: int,
    session: SessionDep,
    user: CurrentUser,
):
    subscription = email_repo.get_subscription(session, subscription_id)
    if subscription is None:
        raise HTTPException(status_code=404, detail="邮件订阅不存在")
    detail = subscription_detail(session, subscription)
    return render(
        request,
        "email/subscription_detail.html",
        user,
        {
            "subscription": subscription,
            "detail": detail,
            "groups": group_repo.list_groups(session),
            "recipients": email_repo.list_recipients(session),
            "body_config_text": json.dumps(
                subscription.body_config_json or {}, ensure_ascii=False, indent=2
            ),
        },
    )


@router.post("/email/subscriptions/{subscription_id}")
async def subscription_update(
    request: Request,
    subscription_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    subscription = email_repo.get_subscription(session, subscription_id)
    if subscription is None:
        return redirect("/email", err="邮件订阅不存在")
    try:
        _apply_subscription(session, subscription, form, user)
        audit(
            session,
            user,
            "email_subscription_update",
            object_type="email_subscription",
            object_id=subscription.id,
            details={"name": subscription.name, "enabled": subscription.enabled},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/email/subscriptions/{subscription_id}", err=str(exc))
    return redirect(f"/email/subscriptions/{subscription_id}", msg="订阅已保存")


@router.post("/email/subscriptions/{subscription_id}/toggle")
async def subscription_toggle(
    request: Request,
    subscription_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    subscription = email_repo.get_subscription(session, subscription_id)
    if subscription is None:
        return redirect("/email", err="邮件订阅不存在")
    subscription.enabled = not subscription.enabled
    audit(
        session,
        user,
        "email_subscription_toggle",
        object_type="email_subscription",
        object_id=subscription.id,
        details={"enabled": subscription.enabled},
    )
    session.commit()
    return redirect("/email", msg="订阅状态已更新")


def _preview_args(request: Request) -> tuple[int, str, str] | None:
    sub_id = (request.query_params.get("subscription_id") or "").strip()
    start = (request.query_params.get("start") or "").strip()
    end = (request.query_params.get("end") or "").strip()
    if not sub_id.isdigit() or not start or not end:
        return None
    return int(sub_id), start, end


@router.get("/email/preview")
async def email_preview(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    args = _preview_args(request)
    if args is None:
        return redirect("/email", err="请选择订阅并填写预览周期")
    subscription_id, start_text, end_text = args
    try:
        start, end = parse_local_period(start_text, end_text)
        preview = services.email.preview(subscription_id, start, end)
    except ValidationError as exc:
        return redirect("/email", err=str(exc))
    content_url = "/email/preview-content?" + urlencode(
        {"subscription_id": subscription_id, "start": start_text, "end": end_text}
    )
    return render(
        request,
        "email/preview.html",
        user,
        {
            "preview": preview,
            "subscription_id": subscription_id,
            "start_text": start_text,
            "end_text": end_text,
            "content_url": content_url,
        },
    )


@router.get("/email/preview-content")
async def email_preview_content(
    request: Request,
    user: CurrentUser,
    services: ServicesDep,
):
    args = _preview_args(request)
    if args is None:
        raise HTTPException(status_code=400, detail="预览参数不完整")
    subscription_id, start_text, end_text = args
    try:
        start, end = parse_local_period(start_text, end_text)
        preview = services.email.preview(subscription_id, start, end)
    except (ValidationError, ConfigurationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return HTMLResponse(
        preview["body_html"],
        headers={"Content-Security-Policy": EMAIL_PREVIEW_CSP},
    )


@router.post("/email/send-manual")
async def email_send_manual(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    subscription_id_text = forms.raw(form, "subscription_id")
    if not subscription_id_text.isdigit():
        return redirect("/email", err="请选择邮件订阅")
    subscription_id = int(subscription_id_text)
    try:
        start, end = parse_local_period(
            forms.raw(form, "start"), forms.raw(form, "end")
        )
        outcome = services.email.enqueue_period(
            subscription_id, start, end, is_manual=True, allow_pending=False
        )
    except (ValidationError, ConfigurationError) as exc:
        return redirect("/email", err=str(exc))
    if outcome.task is None:
        pending = "、".join(outcome.digest.pending_groups) or "未知"
        return redirect(
            "/email",
            err=f"该周期仍有群总结未完成（{pending}），未创建邮件任务。可先预览或稍后重试。",
        )
    audit(
        session,
        user,
        "email_manual_enqueue",
        object_type="email_send_task",
        object_id=outcome.task.id,
        details={"subscription_id": subscription_id},
    )
    session.commit()
    return redirect(
        f"/email/tasks/{outcome.task.id}",
        msg=f"已创建邮件发送任务 #{outcome.task.id}",
    )


@router.get("/email/tasks/{task_id}")
async def email_task_detail(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    task = services.email.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="邮件任务不存在")
    subscription = email_repo.get_subscription(session, task.subscription_id)
    return render(
        request,
        "email/task_detail.html",
        user,
        {"task": task, "subscription": subscription},
    )


@router.get("/email/tasks/{task_id}/content")
async def email_task_content(
    task_id: int,
    user: CurrentUser,
    services: ServicesDep,
):
    task = services.email.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="邮件任务不存在")
    return HTMLResponse(
        task.body_html,
        headers={"Content-Security-Policy": EMAIL_PREVIEW_CSP},
    )


@router.post("/email/tasks/{task_id}/retry")
async def email_task_retry(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        task = services.email.retry_task(task_id)
        audit(
            session,
            user,
            "email_task_retry",
            object_type="email_send_task",
            object_id=task.id,
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/email/tasks/{task_id}", err=str(exc))
    return redirect(f"/email/tasks/{task_id}", msg="邮件任务已重新排队")


@router.post("/email/tasks/{task_id}/cancel")
async def email_task_cancel(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        task = services.email.cancel_task(task_id)
        audit(
            session,
            user,
            "email_task_cancel",
            object_type="email_send_task",
            object_id=task.id,
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/email/tasks/{task_id}", err=str(exc))
    return redirect(f"/email/tasks/{task_id}", msg="邮件任务已取消")


@router.get("/email/tasks")
async def email_tasks_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    status = (request.query_params.get("status") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    rows, total = services.email.list_tasks(
        status=status or None,
        limit=size,
        offset=(page - 1) * size,
    )
    current, pages, _offset = page_window(total, page, size)
    subscription_map = {
        subscription.id: subscription.name
        for subscription in email_repo.list_subscriptions(session)
    }
    return render(
        request,
        "email/tasks.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "status": status,
            "subscription_map": subscription_map,
        },
    )
