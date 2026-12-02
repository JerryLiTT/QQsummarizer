from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from app.core.exceptions import ConfigurationError, ValidationError
from app.database.models import Group, QQSendTask, Summary
from app.database.repositories import groups as group_repo
from app.database.repositories import prompts as prompt_repo
from app.database.repositories import summaries as summary_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.services.config_service import ConfigService
from app.web import forms
from app.web.utils import (
    audit,
    local_range,
    page_number,
    page_size,
    page_window,
    redirect,
    render,
)

router = APIRouter()


@router.get("/summaries")
async def summary_list(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
):
    error = ""
    try:
        start, end, start_text, end_text = local_range(request)
    except ValidationError as exc:
        error = str(exc)
        start = end = None
        start_text = end_text = ""
    group_id = (request.query_params.get("group_id") or "").strip()
    keyword = (request.query_params.get("keyword") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    rows, total = summary_repo.list_summaries(
        session,
        group_id=group_id or None,
        start=start,
        end=end,
        keyword=keyword or None,
        limit=size,
        offset=(page - 1) * size,
    )
    current, pages, _offset = page_window(total, page, size)
    group_map = {
        group.group_id: group.group_name or group.group_id
        for group in group_repo.list_groups(session)
    }
    return render(
        request,
        "summaries/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "groups": group_repo.list_groups(session),
            "group_map": group_map,
            "filters": {
                "group_id": group_id,
                "keyword": keyword,
                "start": start_text,
                "end": end_text,
            },
            "error": error,
        },
    )


@router.get("/summaries/{summary_pk}")
async def summary_detail(
    request: Request,
    summary_pk: int,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    summary = session.get(Summary, summary_pk)
    if summary is None:
        raise HTTPException(status_code=404, detail="总结不存在")
    group = session.scalar(select(Group).where(Group.group_id == summary.group_id))
    qq_tasks = list(
        session.scalars(
            select(QQSendTask)
            .where(QQSendTask.summary_id == summary.id)
            .order_by(QQSendTask.created_at.desc())
        )
    )
    config = ConfigService(session)
    return render(
        request,
        "summaries/detail.html",
        user,
        {
            "summary": summary,
            "group": group,
            "group_name": group.group_name if group else summary.group_id,
            "qq_tasks": qq_tasks,
            "default_recipient": config.get_str("qq_default_recipient"),
            "qq_enabled": config.get_bool("qq_global_enabled"),
            "prompt_version": (
                prompt_repo.get_version(session, summary.prompt_version_id)
                if summary.prompt_version_id
                else None
            ),
        },
    )


@router.post("/summaries/{summary_pk}/send-qq")
async def send_qq(
    request: Request,
    summary_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    summary = session.get(Summary, summary_pk)
    if summary is None:
        return redirect("/summaries", err="总结不存在")
    recipient = forms.raw(form, "recipient")
    try:
        task = services.qq.enqueue_for_summary(
            summary.id,
            recipient_qq=recipient or None,
            is_manual=True,
        )
        audit(
            session,
            user,
            "qq_manual_enqueue",
            object_type="qq_send_task",
            object_id=task.id,
            details={"summary_id": summary.id, "recipient": task.recipient_qq},
        )
        session.commit()
    except (ConfigurationError, ValidationError) as exc:
        session.rollback()
        return redirect(f"/summaries/{summary_pk}", err=str(exc))
    return redirect(f"/summaries/{summary_pk}", msg=f"已创建 QQ 发送任务 #{task.id}")


@router.post("/summaries/{summary_pk}/regenerate")
async def regenerate(
    request: Request,
    summary_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    summary = session.get(Summary, summary_pk)
    if summary is None:
        return redirect("/summaries", err="总结不存在")
    group = session.scalar(select(Group).where(Group.group_id == summary.group_id))
    if group is None:
        return redirect("/summaries", err="总结对应的群不存在")
    provider = forms.raw(form, "provider")
    if provider not in ("", "auto", "deepseek", "doubao"):
        provider = ""
    current_version = prompt_repo.current_version(session, group.group_id)
    task = summary_repo.create_manual_task(
        session,
        group=group,
        period_start=summary.period_start,
        period_end=summary.period_end,
        prompt_version_id=current_version.id if current_version else None,
        requested_by=user.username,
        max_retries=ConfigService(session).get_int("summary_max_retries"),
    )
    task.ai_provider = "" if provider in ("", "auto") else provider
    audit(
        session,
        user,
        "summary_regenerate",
        object_type="summary_task",
        object_id=task.id,
        details={
            "summary_id": summary.id,
            "provider": provider or "auto",
            "previous_version": summary.version,
        },
    )
    session.commit()
    return redirect("/tasks", msg=f"已创建重新生成任务 #{task.id}，完成后生成新版本")
