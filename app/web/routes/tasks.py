from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from app.core.exceptions import ValidationError
from app.database.models import SummaryChunk, SummaryTask
from app.database.repositories import groups as group_repo
from app.database.repositories import summaries as summary_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.scheduler.task_queue import enqueue_due_tasks
from app.web.utils import (
    audit,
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
):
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
    if rows:
        chunk_rows = session.execute(
            select(SummaryChunk.summary_task_id, SummaryChunk.status, func.count())
            .where(SummaryChunk.summary_task_id.in_([row.id for row in rows]))
            .group_by(SummaryChunk.summary_task_id, SummaryChunk.status)
        )
        for task_id, chunk_status, count in chunk_rows:
            chunk_map.setdefault(int(task_id), {})[str(chunk_status)] = int(count)
    return render(
        request,
        "tasks/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "groups": group_repo.list_groups(session),
            "group_map": {
                group.group_id: group.group_name or group.group_id
                for group in group_repo.list_groups(session)
            },
            "chunk_map": chunk_map,
            "filters": {"status": status, "group_id": group_id},
        },
    )


@router.post("/tasks/{task_id}/retry")
async def task_retry(
    request: Request,
    task_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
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
):
    task = session.get(SummaryTask, task_id)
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
