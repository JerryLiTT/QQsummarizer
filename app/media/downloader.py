from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.database.database import Database
from app.database.models import MediaFile
from app.database.repositories import messages as messages_repo
from app.media.storage import (
    build_storage_path,
    guess_mime,
    is_within,
)
from app.napcat.client import NapCatClient, NapCatError
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)


class MediaDownloader:
    def __init__(
        self,
        db: Database,
        media_root: Path,
        client: NapCatClient,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._db = db
        self._root = media_root
        self._client = client
        self._http = http_client or httpx.AsyncClient(
            follow_redirects=True, timeout=httpx.Timeout(120.0, connect=15.0)
        )

    async def close(self) -> None:
        await self._http.aclose()

    def _config(self, session: Session) -> tuple[int, int, int]:
        config = ConfigService(session)
        return (
            config.get_int("media_max_file_bytes"),
            config.get_int("media_quota_bytes"),
            config.get_int("disk_min_free_bytes"),
        )

    def _set_status(self, media_id: int, status: str, error: str = "") -> None:
        with self._db.session() as session:
            media = session.get(MediaFile, media_id)
            if media is not None:
                media.download_status = status
                media.download_error = error[:2000]

    async def download_one(self, media_id: int) -> bool:
        with self._db.session() as session:
            media = session.get(MediaFile, media_id)
            if media is None or media.download_status != "pending":
                return False
            max_bytes, _, min_free = self._config(session)
            if not _has_disk_space(self._root, min_free):
                media.download_status = "failed"
                media.download_error = "系统盘剩余空间不足，暂停媒体下载"
                return False
            if media.size_bytes >= max_bytes:
                media.download_status = "skipped"
                media.download_error = "文件不小于下载上限，已跳过"
                return False
            group_id = media.group_id
            original = media.original_filename
            media_type = media.media_type
            message_time = media.message_time or now_utc()
            source_reference = media.source_reference

        url, _reference = await self._resolve_url_from_reference(
            source_reference, media_type, group_id
        )
        if not url:
            self._set_status(media_id, "failed", "无法从 NapCat 获取媒体下载地址")
            return False

        target, stored_name = build_storage_path(
            self._root,
            group_id=group_id,
            original_filename=original,
            media_type=media_type,
            moment=message_time,
        )
        if not is_within(self._root, target):
            self._set_status(media_id, "failed", "存储路径校验失败")
            return False
        temp_path = target.with_suffix(target.suffix + ".part")
        try:
            written, mime = await self._stream_to_file(url, temp_path, max_bytes)
            if written >= max_bytes:
                temp_path.unlink(missing_ok=True)
                self._set_status(media_id, "skipped", "文件达到或超过下载上限，已跳过")
                return False
            os.replace(temp_path, target)
            relative = target.relative_to(self._root).as_posix()
            with self._db.session() as session:
                media = session.get(MediaFile, media_id)
                if media is None:
                    target.unlink(missing_ok=True)
                    return False
                messages_repo.mark_media_downloaded(
                    session,
                    media,
                    stored_filename=stored_name,
                    local_path=relative,
                    size_bytes=written,
                    mime_type=mime,
                )
            return True
        except ValueError as exc:
            temp_path.unlink(missing_ok=True)
            self._set_status(media_id, "skipped", str(exc) or "文件超过下载上限")
            return False
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            message = f"{type(exc).__name__}: {exc}"
            logger.warning("媒体下载失败 id=%s: %s", media_id, message)
            self._set_status(media_id, "failed", message)
            return False

    async def _resolve_url_from_reference(
        self, source_reference: str, media_type: str, group_id: str
    ) -> tuple[str, dict[str, Any]]:
        try:
            reference = json.loads(source_reference or "{}")
        except json.JSONDecodeError:
            reference = {}
        if not isinstance(reference, dict):
            reference = {}
        url = str(reference.get("url") or "")
        if url:
            return url, reference

        file_id = str(reference.get("file_id") or "")
        file_token = str(reference.get("file") or "")
        if media_type == "file":
            if file_id:
                try:
                    url = await self._client.get_group_file_url(
                        group_id,
                        file_id,
                        int(reference["busid"]) if reference.get("busid") else None,
                    )
                except (NapCatError, ValueError):
                    url = ""
            if not url and file_id:
                info = await self._client.get_file(file_id)
                if info:
                    url = str(info.get("url") or "")
        elif media_type == "image" and file_token:
            info = await self._client.get_image(file_token)
            if info:
                url = str(info.get("url") or "")
        elif media_type == "video" and file_token:
            info = await self._client.get_file(file_token)
            if info:
                url = str(info.get("url") or "")
        return url, reference

    async def _stream_to_file(
        self, url: str, target: Path, max_bytes: int
    ) -> tuple[int, str]:
        written = 0
        mime = "application/octet-stream"
        async with self._http.stream("GET", url) as response:
            response.raise_for_status()
            content_length = response.headers.get("content-length")
            if content_length:
                try:
                    known_length = int(content_length)
                except ValueError:
                    known_length = 0
                if known_length >= max_bytes:
                    raise ValueError("文件达到或超过下载上限")
            mime = guess_mime(target.name, response.headers.get("content-type"))
            with target.open("wb") as handle:
                async for chunk in response.aiter_bytes(64 * 1024):
                    written += len(chunk)
                    if written >= max_bytes:
                        raise ValueError("文件达到或超过下载上限")
                    handle.write(chunk)
        return written, mime

    async def process_pending(self, limit: int = 10) -> int:
        with self._db.session() as session:
            pending = messages_repo.pending_media(session, limit=limit)
            ids = [media.id for media in pending]
        processed = 0
        for media_id in ids:
            if await self.download_one(media_id):
                processed += 1
        return processed

    def delete_file(self, media: MediaFile) -> bool:
        if not media.local_path:
            return True
        path = (self._root / media.local_path).resolve()
        if not is_within(self._root, path):
            logger.error("拒绝删除媒体目录之外的文件", extra={"media_id": media.id})
            return False
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            logger.warning("删除媒体文件失败 id=%s: %s", media.id, exc)
            return False


def _has_disk_space(path: Path, min_free: int) -> bool:
    try:
        import shutil

        usage = shutil.disk_usage(path)
        return usage.free >= min_free
    except OSError:
        return True


def media_bytes_on_disk(media_root: Path) -> int:
    total = 0
    if not media_root.exists():
        return 0
    for path in media_root.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total
