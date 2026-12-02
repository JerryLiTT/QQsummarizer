from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from app.cloud_client import CloudError
from app.cloud_sync import CLOUD_CANCEL_STATES, CLOUD_JOB_STATES, CLOUD_RETRY_STATES, CloudSync
from app.core.exceptions import ValidationError
from app.database.models import Summary, SummaryChunk, SummaryTask
from app.database.repositories import groups as group_repo
from app.database.repositories import summaries as summary_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.scheduler.task_queue import enqueue_due_tasks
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


@router.get("/tasks")
async def task_list(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    cloud_mode = getattr(services, "cloud_sync", None) is not None
    show_backfill = services.settings.cloud_mode
    status = (request.query_params.get("status") or "").strip()
    group_id = (request.query_params.get("group_id") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    rows, total = summary_repo.list_tasks(
        session,
        status=status or None,
        group_id=group_id or None,
        limit=size,
        offset=(page - 1) * size,
    )
    current, pages, _offset = page_window(total, page, size)
    chunk_map: dict[int, dict[str, int]] = {}
    summary_map: dict[int, int] = {}
    if rows:
        task_ids = [row.id for row in rows]
        chunk_rows = session.execute(
            select(SummaryChunk.summary_task_id, SummaryChunk.status, func.count())
            .where(SummaryChunk.summary_task_id.in_(task_ids))
            .group_by(SummaryChunk.summary_task_id, SummaryChunk.status)
        )
        for task_id, chunk_status, count in chunk_rows:
            chunk_map.setdefault(int(task_id), {})[str(chunk_status)] = int(count)
        summary_map = dict(session.execute(
            select(Summary.summary_task_id, func.max(Summary.id))
            .where(Summary.summary_task_id.in_(task_ids))
            .group_by(Summary.summary_task_id)
        ).all())
    groups = group_repo.list_groups(session)
    backfill_tasks = []
    start_date = end_date = backfill_error = ""
    if show_backfill:
        start_date = (request.query_params.get("start") or "").strip()
        end_date = (request.query_params.get("end") or "").strip()
        try:
            start, end, _, _ = local_range(request)
            if start is not None and end is not None and start >= end:
                raise ValidationError("补采开始日期不能晚于结束日期")
        except ValidationError as exc:
            backfill_error = str(exc)
        else:
            backfill_tasks = sorted(
                (
                    task for task in services.backfill.tasks()
                    if (not group_id or task["group_id"] == group_id)
                    and (start is None or datetime.fromisoformat(task["through_at"]) >= start)
                    and (end is None or datetime.fromisoformat(task["from_at"]) < end)
                ),
                key=lambda task: (task["state"] != "complete", task["updated_at"] or ""),
                reverse=True,
            )
    return render(
        request,
        "tasks/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "groups": groups,
            "group_map": {
                group.group_id: group.group_name or group.group_id
                for group in groups
            },
            "chunk_map": chunk_map,
            "summary_map": summary_map,
            "filters": {"status": status, "group_id": group_id, "start": start_date, "end": end_date},
            "cloud_mode": cloud_mode,
            "cloud_status": CloudSync.status(session) if cloud_mode else {},
            "show_backfill": show_backfill,
            "backfill_tasks": backfill_tasks,
            "backfill_error": backfill_error,
            "cloud_job_labels": {state: values[1] for state, values in CLOUD_JOB_STATES.items()},
            "cloud_retry_states": CLOUD_RETRY_STATES,
            "cloud_cancel_states": CLOUD_CANCEL_STATES,
        },
    )


async def _cloud_task_action(
    action: str, task: SummaryTask | None, cloud: CloudSync | None, session: SessionDep,
    user: AdminUser,
):
    if task is None:
        return redirect("/tasks", err="任务不存在")
    if task.cloud_job_id is None:
        return redirect("/tasks", err="该任务来自旧的桌面队列")
    if cloud is None:
        return redirect("/tasks", err="云端总结服务未配置")
    try:
        await cloud.job_action(action, job_id=task.cloud_job_id)
        audit(
            session, user, f"cloud_summary_{action}", object_type="cloud_summary_task",
            object_id=task.cloud_job_id, details={"group_id": task.group_id},
        )
        session.commit()
    except CloudError as exc:
        session.rollback()
        return redirect("/tasks", err=str(exc))
    return redirect("/tasks", msg="云端任务已重新排队" if action == "retry" else "云端任务已取消")


@router.post("/tasks/{task_id}/retry")
async def task_retry(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    cloud = getattr(services, "cloud_sync", None)
    task = session.get(SummaryTask, task_id)
    if cloud is not None or (task is not None and task.cloud_job_id is not None):
        return await _cloud_task_action("retry", task, cloud, session, user)
    try:
        task = services.summaries.retry_task(task_id)
        audit(
            session,
            user,
            "summary_task_retry",
            object_type="summary_task",
            object_id=task.id,
            details={"group_id": task.group_id},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/tasks", err=str(exc))
    return redirect("/tasks", msg=f"任务 #{task_id} 已重新排队")


@router.post("/tasks/{task_id}/cancel")
async def task_cancel(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    task = session.get(SummaryTask, task_id)
    cloud = getattr(services, "cloud_sync", None)
    if cloud is not None or (task is not None and task.cloud_job_id is not None):
        return await _cloud_task_action("cancel", task, cloud, session, user)
    if task is None:
        return redirect("/tasks", err="任务不存在")
    if task.status != "queued":
        return redirect("/tasks", err="只有排队中的任务可以取消")
    summary_repo.finish_task(session, task, "failed", error="管理员取消")
    audit(
        session,
        user,
        "summary_task_cancel",
        object_type="summary_task",
        object_id=task.id,
        details={"group_id": task.group_id},
    )
    session.commit()
    return redirect("/tasks", msg=f"任务 #{task_id} 已取消")


@router.post("/tasks/enqueue")
async def enqueue_now(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    cloud = getattr(services, "cloud_sync", None)
    if cloud is not None:
        try:
            await cloud.job_action("run_due")
            audit(session, user, "cloud_summary_run_due", object_type="scheduler")
            session.commit()
        except CloudError as exc:
            session.rollback()
            return redirect("/tasks", err=str(exc))
        return redirect("/tasks", msg="已请求云端检查并处理到期任务")
    created = await asyncio.to_thread(enqueue_due_tasks, services.db)
    audit(
        session,
        user,
        "summary_tasks_enqueue",
        object_type="scheduler",
        details={"created": created},
    )
    session.commit()
    return redirect("/tasks", msg=f"已检查到期周期，新建 {created} 个任务")
