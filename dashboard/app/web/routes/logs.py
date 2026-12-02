from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, select

from app.core.timezone import now_utc
from app.database.models import AuditEvent
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.media.storage import is_within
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

_SAFE_LOG_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _tail(path: Path, *, max_bytes: int = 200_000, max_lines: int = 500) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read()
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]
    return lines[-max_lines:][::-1]


@router.get("/logs")
async def logs_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    action = (request.query_params.get("action") or "").strip()
    username = (request.query_params.get("username") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    conditions = []
    if action:
        conditions.append(AuditEvent.action.contains(action))
    if username:
        conditions.append(AuditEvent.username.contains(username))
    total = int(
        session.scalar(
            select(func.count()).select_from(AuditEvent).where(*conditions)
        )
        or 0
    )
    current, pages, offset = page_window(total, page, size)
    rows = list(
        session.scalars(
            select(AuditEvent)
            .where(*conditions)
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .limit(size)
            .offset(offset)
        )
    )
    log_files = []
    for path in sorted(services.settings.log_dir.glob("*")):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        log_files.append(
            {
                "name": path.name,
                "size": stat.st_size,
                "modified_at": stat.st_mtime,
                "is_current": path.resolve() == services.settings.log_file.resolve(),
            }
        )
    return render(
        request,
        "logs/index.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "filters": {"action": action, "username": username},
            "log_files": log_files,
            "tail": _tail(services.settings.log_file),
            "log_path": services.settings.log_file,
            "now": now_utc(),
        },
    )


@router.post("/logs/delete")
async def log_delete(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    name = forms.required_text(form, "filename", "日志文件名", max_length=128)
    if not _SAFE_LOG_NAME.match(name):
        return redirect("/logs", err="日志文件名不合法")
    path = (services.settings.log_dir / name).resolve()
    if not is_within(services.settings.log_dir, path) or not path.is_file():
        return redirect("/logs", err="日志文件不存在")
    if path == services.settings.log_file.resolve():
        return redirect("/logs", err="当前正在写入的日志文件不能被删除")
    try:
        path.unlink()
    except OSError as exc:
        return redirect("/logs", err=f"删除日志文件失败：{exc}")
    audit(
        session,
        user,
        "log_delete",
        object_type="log_file",
        object_id=name,
    )
    session.commit()
    return redirect("/logs", msg=f"日志文件 {name} 已删除")


@router.get("/logs/download/{name}")
async def log_download(
    name: str,
    user: CurrentUser,
    services: ServicesDep,
):
    if not _SAFE_LOG_NAME.match(name):
        raise HTTPException(status_code=404, detail="日志文件不存在")
    path = (services.settings.log_dir / name).resolve()
    if not is_within(services.settings.log_dir, path) or not path.is_file():
        raise HTTPException(status_code=404, detail="日志文件不存在")
    return FileResponse(
        path,
        media_type="text/plain; charset=utf-8",
        filename=name,
        content_disposition_type="attachment",
    )
