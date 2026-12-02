from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import func, select

from app.cloud_client import CloudError
from app.core.exceptions import ConfigurationError, ValidationError
from app.core.timezone import as_local
from app.database.models import Group, QQSendTask, Summary, SummaryTask
from app.database.repositories import groups as group_repo
from app.database.repositories import prompts as prompt_repo
from app.database.repositories import summaries as summary_repo
from app.database.repositories import system as system_repo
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
    size = page_size(request.query_params.get("size"), default=12, maximum=50)
    groups = group_repo.list_groups(session)
    group_map = {group.group_id: group.group_name or group.group_id for group in groups}
    search_filters = {"start": start, "end": end, "keyword": keyword or None}
    filtered = bool(start or end or keyword)
    heads = summary_repo.latest_by_group(session, group_id=None, **search_filters)
    group_ids = set(heads)
    if not filtered:
        group_ids.update(group_map)
    if group_id:
        group_ids.add(group_id)
    group_cards = [
        {"group_id": key, "name": group_map.get(key, key), "latest": heads.get(key)}
        for key in sorted(group_ids, key=lambda key: (group_map.get(key, key), key))
    ]
    group_cards.sort(key=lambda card: (
        card["latest"]["created_at"] if card["latest"] else datetime.min
    ), reverse=True)
    rows = []
    total = 0
    current = pages = 1
    read_through = None
    if group_id:
        filters = {"group_id": group_id, **search_filters}
        rows, total = summary_repo.list_summaries(
            session, **filters, newest_first=True, limit=size, offset=(page - 1) * size,
        )
        current, pages, offset = page_window(total, page, size)
        if total and current != page:
            rows, _ = summary_repo.list_summaries(
                session, **filters, newest_first=True, limit=size, offset=offset,
            )
        if not (filtered or error) and current == 1 and rows:
            # Mark the newest arrival present when this group was opened.
            read_through = session.scalar(select(func.max(Summary.id)).where(Summary.group_id == group_id))
    return render(
        request,
        "summaries/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "group_cards": group_cards,
            "group_map": group_map,
            "unread_groups": summary_repo.unread_groups(session, user.id),
            "summary_style": system_repo.summary_style(session, user.id),
            "read_through": read_through,
            "filtered": filtered,
            "filters": {
                "group_id": group_id,
                "keyword": keyword,
                "start": start_text,
                "end": end_text,
            },
            "error": error,
        },
    )


@router.get("/api/summaries/unread")
async def summary_unread(session: SessionDep, user: CurrentUser):
    return {"groups": sorted(summary_repo.unread_groups(session, user.id))}


@router.post("/summaries/{summary_pk}/read", status_code=204)
async def summary_read(summary_pk: int, session: SessionDep, user: CurrentUser, form: CsrfForm):
    summary = session.get(Summary, summary_pk)
    if summary is None:
        raise HTTPException(status_code=404, detail="总结不存在")
    summary_repo.mark_read(session, user.id, summary)
    session.commit()
    return Response(status_code=204)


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
    cloud_mode = getattr(services, "cloud_sync", None) is not None
    task = session.get(SummaryTask, summary.summary_task_id) if summary.summary_task_id else None
    return render(
        request,
        "summaries/detail.html",
        user,
        {
            "summary": summary,
            "summary_style": system_repo.summary_style(session, user.id),
            "group": group,
            "group_name": group.group_name if group else summary.group_id,
            "qq_tasks": qq_tasks,
            "default_recipient": config.get_str("qq_default_recipient"),
            "qq_enabled": config.get_bool("qq_global_enabled"),
            "cloud_mode": cloud_mode,
            "can_regenerate": (
                summary.cloud_job_id is None
                or (cloud_mode and task is not None and task.cloud_state == "archived")
            ),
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
    services: ServicesDep,
):
    summary = session.get(Summary, summary_pk)
    if summary is None:
        return redirect("/summaries", err="总结不存在")
    cloud = getattr(services, "cloud_sync", None)
    if cloud is not None:
        try:
            if summary.cloud_job_id is not None:
                await cloud.job_action("regenerate", job_id=summary.cloud_job_id)
            else:
                await cloud.job_action(
                    "enqueue", group_id=summary.group_id,
                    start=as_local(summary.period_start).isoformat(),
                    end=as_local(summary.period_end).isoformat(),
                )
            audit(
                session, user, "cloud_summary_regenerate", object_type="summary",
                object_id=summary.id, details={"cloud_job_id": summary.cloud_job_id},
            )
            session.commit()
        except CloudError as exc:
            session.rollback()
            return redirect(f"/summaries/{summary_pk}", err=str(exc))
        return redirect("/tasks", msg="已向云端提交重新生成请求")
    if summary.cloud_job_id is not None:
        return redirect(f"/summaries/{summary_pk}", err="云端总结服务未配置")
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
