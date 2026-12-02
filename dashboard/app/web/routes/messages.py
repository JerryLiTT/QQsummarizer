from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select

from app.core.exceptions import ValidationError
from app.database.models import Group, MediaFile, Message, RecallEvent
from app.database.repositories import groups as group_repo
from app.database.repositories import messages as message_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.media.storage import is_within
from app.services.config_service import MEDIA_ATTACHMENT_LABELS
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


def _group_map(session) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {
        group.group_id: group.group_name or group.group_id
        for group in group_repo.list_groups(session)
    }


@router.get("/messages")
async def messages_page(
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
    sender_id = (request.query_params.get("sender_id") or "").strip()
    keyword = (request.query_params.get("keyword") or "").strip()
    recalled_raw = (request.query_params.get("recalled") or "").strip()
    recalled = None
    if recalled_raw == "yes":
        recalled = True
    elif recalled_raw == "no":
        recalled = False
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    rows, total = message_repo.list_messages(
        session,
        group_id=group_id or None,
        sender_id=sender_id or None,
        start=start,
        end=end,
        keyword=keyword or None,
        recalled=recalled,
        limit=size,
        offset=(page - 1) * size,
    )
    current, pages, _offset = page_window(total, page, size)
    return render(
        request,
        "messages/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "groups": group_repo.list_groups(session),
            "group_map": _group_map(session),
            "filters": {
                "group_id": group_id,
                "sender_id": sender_id,
                "keyword": keyword,
                "recalled": recalled_raw,
                "start": start_text,
                "end": end_text,
            },
            "error": error,
            "live_fragment": request.query_params.get("fragment") == "results",
            "live_messages": page == 1 and not error,
        },
    )


@router.get("/recalls")
async def recalls_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
):
    group_id = (request.query_params.get("group_id") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    rows, total = message_repo.list_recalls(
        session,
        group_id=group_id or None,
        limit=size,
        offset=(page - 1) * size,
    )
    current, pages, _offset = page_window(total, page, size)
    return render(
        request,
        "recalls/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "groups": group_repo.list_groups(session),
            "group_map": _group_map(session),
            "selected_group": group_id,
        },
    )


@router.get("/media")
async def media_page(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    group_id = (request.query_params.get("group_id") or "").strip()
    media_type = (request.query_params.get("media_type") or "").strip()
    status = (request.query_params.get("status") or "").strip()
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    conditions = []
    if group_id:
        conditions.append(MediaFile.group_id == group_id)
    if media_type:
        conditions.append(MediaFile.media_type == media_type)
    if status:
        conditions.append(MediaFile.download_status == status)
    total = int(
        session.scalar(
            select(func.count()).select_from(MediaFile).where(*conditions)
        )
        or 0
    )
    current, pages, offset = page_window(total, page, size)
    rows = list(
        session.scalars(
            select(MediaFile)
            .where(*conditions)
            .order_by(MediaFile.message_time.desc(), MediaFile.id.desc())
            .limit(size)
            .offset(offset)
        )
    )
    summary = session.execute(
        select(
            MediaFile.media_type,
            MediaFile.download_status,
            func.count(),
            func.coalesce(func.sum(MediaFile.size_bytes), 0),
        )
        .where(*conditions)
        .group_by(MediaFile.media_type, MediaFile.download_status)
    )
    stats: list[dict[str, object]] = []
    for media_type_value, status_value, count, size_value in summary:
        stats.append(
            {
                "media_type": media_type_value,
                "status": status_value,
                "count": int(count),
                "bytes": int(size_value or 0),
            }
        )
    return render(
        request,
        "media/list.html",
        user,
        {
            "rows": rows,
            "total": total,
            "page": current,
            "pages": pages,
            "groups": group_repo.list_groups(session),
            "group_map": _group_map(session),
            "filters": {
                "group_id": group_id,
                "media_type": media_type,
                "status": status,
            },
            "stats": stats,
            "quota": services.quota.status(),
            "media_labels": MEDIA_ATTACHMENT_LABELS,
            "direct_enabled": services.settings.cloud_mode,
        },
    )


@router.get("/media/downloads")
async def media_downloads(
    request: Request, session: SessionDep, user: CurrentUser, services: ServicesDep,
):
    if not services.settings.cloud_mode:
        raise HTTPException(status_code=404, detail="当前面板未接入 SnowLuma")
    selected = list(dict.fromkeys(request.query_params.getlist("media_id")))
    if not selected:
        return redirect("/media", err="请先勾选附件")
    if len(selected) > 50:
        return redirect("/media", err="一次最多选择 50 个附件")
    if any(not value.isascii() or not value.isdecimal() or len(value) > 19
           or not 0 < int(value) < 2**63 for value in selected):
        raise HTTPException(status_code=400, detail="附件编号无效")
    ids = list(dict.fromkeys(int(value) for value in selected))
    items = {item.id: item for item in session.scalars(select(MediaFile).where(MediaFile.id.in_(ids)))}
    limiter = asyncio.Semaphore(6)

    async def resolve(media_id: int):
        item = items.get(media_id)
        if item is None:
            return {"id": media_id, "media": None, "url": ""}
        async with limiter:
            return {"id": media_id, "media": item, "url": await services.media.direct_url(item)}

    results = await asyncio.gather(*(resolve(media_id) for media_id in ids))
    response = render(request, "media/list.html", user, {"direct_results": results, "media_labels": MEDIA_ATTACHMENT_LABELS})
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/media/{media_pk}/file")
async def media_file(
    media_pk: int,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    media = session.get(MediaFile, media_pk)
    if services.settings.cloud_mode:
        if media is None:
            raise HTTPException(status_code=404, detail="附件记录不存在")
        url = await services.media.direct_url(media)
        if not url:
            raise HTTPException(status_code=404, detail="SnowLuma 未返回可用的 QQ 直链，附件可能已过期")
        return RedirectResponse(
            url, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )
    if media is None or media.download_status != "downloaded" or not media.local_path:
        raise HTTPException(status_code=404, detail="媒体文件不存在或未下载")
    path = (services.settings.media_dir / media.local_path).resolve()
    if not is_within(services.settings.media_dir, path):
        raise HTTPException(status_code=404, detail="媒体路径无效")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="媒体文件已在磁盘上缺失")
    filename = media.original_filename or media.stored_filename or Path(media.local_path).name
    return FileResponse(
        path,
        media_type=media.mime_type or "application/octet-stream",
        filename=filename,
        content_disposition_type="attachment",
    )


@router.post("/media/{media_pk}/delete")
async def media_delete(
    request: Request,
    media_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    media = session.get(MediaFile, media_pk)
    if media is None:
        return redirect("/media", err="媒体记录不存在")
    if not services.quota.remove_file_for_record(media):
        session.rollback()
        return redirect("/media", err="删除磁盘文件失败，数据库状态未修改")
    audit(
        session,
        user,
        "media_delete",
        object_type="media",
        object_id=media.id,
        details={"group_id": media.group_id, "message_id": media.message_id},
    )
    session.commit()
    return redirect("/media", msg="媒体文件已删除，数据库状态已更新")


@router.post("/media/{media_pk}/retry")
async def media_retry(
    request: Request,
    media_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    media = session.get(MediaFile, media_pk)
    if media is None:
        return redirect("/media", err="媒体记录不存在")
    if media.download_status == "downloaded":
        return redirect("/media", err="该媒体已下载，无需重新下载")
    media.download_status = "pending"
    media.download_error = ""
    audit(
        session,
        user,
        "media_retry",
        object_type="media",
        object_id=media.id,
        details={"group_id": media.group_id, "message_id": media.message_id},
    )
    session.commit()
    return redirect("/media", msg="已重新排队下载")


@router.get("/messages/{message_pk}")
async def message_detail(
    message_pk: int,
    session: SessionDep,
    user: CurrentUser,
):
    message = session.get(Message, message_pk)
    if message is None:
        raise HTTPException(status_code=404, detail="消息不存在")
    group = session.scalar(select(Group).where(Group.group_id == message.group_id))
    recall = session.scalar(
        select(RecallEvent).where(
            RecallEvent.group_id == message.group_id,
            RecallEvent.original_message_id == message.message_id,
        )
    )
    return {
        "id": message.id,
        "group_id": message.group_id,
        "group_name": group.group_name if group else message.group_id,
        "sender_id": message.sender_id,
        "sender_name": message.sender_name,
        "message_time": message.message_time,
        "text_content": message.text_content,
        "segments": message.message_segments_json,
        "reply_to_message_id": message.reply_to_message_id,
        "is_recalled": message.is_recalled,
        "recall": (
            {
                "recall_time": recall.recall_time,
                "original_time": recall.original_time,
                "content": recall.original_message_content,
                "raw": recall.original_raw_message,
            }
            if recall
            else None
        ),
    }
