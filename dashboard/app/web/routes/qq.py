from __future__ import annotations

from fastapi import APIRouter, Request
from sqlalchemy import select

from app.core.exceptions import ConfigurationError, ValidationError
from app.database.models import Group, Summary
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.services.config_service import ConfigService
from app.web import forms
from app.web.utils import (
    audit,
    page_number,
    page_size,
    page_window,
    redirect,
    render,
)

router = APIRouter()


@router.get("/qq")
async def qq_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    status = (request.query_params.get("status") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    rows, total = services.qq.list_tasks(
        status=status or None,
        limit=size,
        offset=(page - 1) * size,
    )
    current, pages, _offset = page_window(total, page, size)
    summary_map = {}
    summary_ids = [task.summary_id for task in rows]
    if summary_ids:
        summaries = session.scalars(
            select(Summary).where(Summary.id.in_(summary_ids))
        )
        summary_map = {summary.id: summary for summary in summaries}
    group_map = {
        group.group_id: group.group_name or group.group_id
        for group in session.scalars(select(Group))
    }
    config = ConfigService(session)
    return render(
        request,
        "qq/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "summary_map": summary_map,
            "group_map": group_map,
            "status": status,
            "global_enabled": config.get_bool("qq_global_enabled"),
            "default_recipient": config.get_str("qq_default_recipient"),
            "max_chars": config.get_int("qq_message_max_length"),
            "max_retries": config.get_int("qq_max_retries"),
        },
    )


@router.post("/qq/send")
async def qq_send(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    summary_id_text = forms.raw(form, "summary_id")
    if not summary_id_text.isdigit():
        return redirect("/qq", err="总结 ID 必须是数字")
    summary_id = int(summary_id_text)
    recipient = forms.raw(form, "recipient")
    try:
        task = services.qq.enqueue_for_summary(
            summary_id, recipient_qq=recipient or None, is_manual=True
        )
        audit(
            session,
            user,
            "qq_manual_enqueue",
            object_type="qq_send_task",
            object_id=task.id,
            details={"summary_id": summary_id, "recipient": task.recipient_qq},
        )
        session.commit()
    except (ConfigurationError, ValidationError) as exc:
        session.rollback()
        return redirect("/qq", err=str(exc))
    return redirect("/qq", msg=f"已创建 QQ 发送任务 #{task.id}")


@router.post("/qq/{task_id}/retry")
async def qq_retry(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        task = services.qq.retry_task(task_id)
        audit(
            session,
            user,
            "qq_task_retry",
            object_type="qq_send_task",
            object_id=task.id,
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/qq", err=str(exc))
    return redirect("/qq", msg=f"发送任务 #{task_id} 已重新排队")


@router.post("/qq/{task_id}/cancel")
async def qq_cancel(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        task = services.qq.cancel_task(task_id)
        audit(
            session,
            user,
            "qq_task_cancel",
            object_type="qq_send_task",
            object_id=task.id,
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/qq", err=str(exc))
    return redirect("/qq", msg=f"发送任务 #{task_id} 已取消")
