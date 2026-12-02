from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import update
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

_QQ_MEDIA_HOSTS = frozenset({
    "c2cpicdw.qpic.cn",
    "gchat.qpic.cn",
    "grouptalk.c2c.qq.com",
    "gxh.vip.qq.com",
    "multimedia.nt.qq.com",
    "multimedia.nt.qq.com.cn",
    "offpic.qpic.cn",
})
_QQ_FILE_CDN = re.compile(r"[a-z0-9-]{1,32}-download\.ftn\.qq\.com")
_QQ_MEDIA_TOKEN = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.=+-]{0,1023}")
_QQ_GROUP_FILE_ID = re.compile(r"/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
ADDRESS_SKIPPED = "媒体地址不属于允许的 QQ 下载服务"
DISABLED_SKIPPED = "已关闭此附件的自动缓存"
SIZE_SKIPPED = (
    "文件不小于下载上限，已跳过",
    "文件达到或超过下载上限，已跳过",
    "文件达到或超过下载上限",
)


def requeue_skipped(session: Session, kind: str, max_bytes: int, reasons: tuple[str, ...]) -> int:
    if max_bytes <= 0 or not reasons:
        return 0
    result = session.execute(update(MediaFile).where(
        MediaFile.media_type == kind, MediaFile.download_status == "skipped",
        MediaFile.download_error.in_(reasons), MediaFile.size_bytes < max_bytes,
    ).values(download_status="pending", download_error=""))
    return result.rowcount


class _MediaDownloadSkipped(Exception):
    pass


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
        self._snowluma = getattr(client, "snowluma", False)
        self._http = http_client or httpx.AsyncClient(
            follow_redirects=not self._snowluma,
            timeout=httpx.Timeout(120.0, connect=15.0),
            trust_env=not self._snowluma,
        )

    async def close(self) -> None:
        await self._http.aclose()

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
            config = ConfigService(session)
            enabled, max_bytes = config.media_download_policy(media.media_type)
            if not enabled or max_bytes <= 0:
                media.download_status = "skipped"
                media.download_error = DISABLED_SKIPPED
                return False
            min_free = config.get_int("disk_min_free_bytes")
            if not _has_disk_space(self._root, min_free):
                media.download_status = "failed"
                media.download_error = "系统盘剩余空间不足，暂停媒体下载"
                return False
            if media.size_bytes >= max_bytes:
                media.download_status = "skipped"
                media.download_error = SIZE_SKIPPED[0]
                return False
            group_id = media.group_id
            original = media.original_filename
            media_type = media.media_type
            message_time = media.message_time or now_utc()
            source_reference = media.source_reference
            message_id = media.message_id

        url, _reference = await self._resolve_url_from_reference(
            source_reference, media_type, group_id, message_id=message_id
        )
        if not url:
            adapter = "SnowLuma" if self._snowluma else "NapCat"
            self._set_status(media_id, "failed", f"无法从 {adapter} 获取媒体下载地址")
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
                self._set_status(media_id, "skipped", SIZE_SKIPPED[1])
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
        except _MediaDownloadSkipped as exc:
            temp_path.unlink(missing_ok=True)
            self._set_status(media_id, "skipped", str(exc))
            return False
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            if self._snowluma:
                # Transport errors can include signed media URLs.
                message = type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    message += f" HTTP {exc.response.status_code}"
            else:
                message = f"{type(exc).__name__}: {exc}"
            logger.warning("媒体下载失败 id=%s: %s", media_id, message)
            self._set_status(media_id, "failed", message)
            return False

    async def direct_url(self, media: MediaFile) -> str:
        """Resolve metadata only. The browser contacts the QQ CDN itself."""
        if not self._snowluma:
            return ""
        try:
            url, _ = await asyncio.wait_for(
                self._resolve_url_from_reference(
                    media.source_reference, media.media_type, media.group_id,
                    message_id=media.message_id, prefer_fresh=True,
                ),
                timeout=10,
            )
        except (asyncio.TimeoutError, NapCatError):
            return ""
        return url if _is_qq_media_url(url) else ""

    async def _message_url(
        self, group_id: str, message_id: str, media_type: str, reference: dict[str, Any]
    ) -> str:
        try:
            message = await asyncio.wait_for(self._client.get_msg(message_id), timeout=7)
        except (asyncio.TimeoutError, NapCatError):
            return ""
        if not message or str(message.get("group_id")) != group_id or str(message.get("message_id")) != message_id:
            return ""
        segments = message.get("message")
        if not isinstance(segments, list):
            return ""
        kinds = ("record",) if media_type == "voice" else ("video", "mface") if media_type == "video" else (media_type,)
        keys = ("file", "file_id", "fid")
        tokens = {str(reference[key]) for key in keys if reference.get(key)}
        candidates = []
        for index, segment in enumerate(segments):
            if not isinstance(segment, dict) or segment.get("type") not in kinds:
                continue
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            candidate_tokens = {str(data[key]) for key in keys if data.get(key)}
            if tokens and not tokens.intersection(candidate_tokens):
                continue
            url = str(data.get("url") or "")
            if not _is_qq_media_url(url):
                continue
            if index == reference.get("segment_index"):
                return url
            candidates.append(url)
        return candidates[0] if len(candidates) == 1 else ""

    async def _resolve_url_from_reference(
        self, source_reference: str, media_type: str, group_id: str,
        *, message_id: str = "", prefer_fresh: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        try:
            reference = json.loads(source_reference or "{}")
        except json.JSONDecodeError:
            reference = {}
        if not isinstance(reference, dict):
            reference = {}
        saved_url = str(reference.get("url") or "")
        if self._snowluma and not _is_qq_media_url(saved_url):
            saved_url = ""
        if saved_url and not prefer_fresh:
            return saved_url, reference
        url = ""

        file_id = str(reference.get("file_id") or "")
        file_token = str(reference.get("file") or "")
        if self._snowluma:
            file_token = file_token if _QQ_MEDIA_TOKEN.fullmatch(file_token) else ""
            if not file_id and media_type == "file":
                file_id = file_token
            if not (_QQ_MEDIA_TOKEN.fullmatch(file_id) or _QQ_GROUP_FILE_ID.fullmatch(file_id)):
                file_id = ""
        if self._snowluma and media_type != "file" and message_id:
            url = await self._message_url(group_id, message_id, media_type, reference)
        if url:
            return url, reference
        if media_type == "file":
            if file_id:
                try:
                    url = await self._client.get_group_file_url(
                        group_id,
                        file_id,
                        int(reference["busid"]) if reference.get("busid") else None,
                    )
                except (NapCatError, TypeError, ValueError, OverflowError):
                    url = ""
            if not url and file_id and not self._snowluma:
                info = await self._client.get_file(file_id)
                if info:
                    url = str(info.get("url") or "")
        elif media_type == "image" and file_token and not prefer_fresh:
            info = await self._client.get_image(file_token)
            if info:
                url = str(info.get("url") or "")
        elif media_type == "video" and file_token and not self._snowluma:
            info = await self._client.get_file(file_token)
            if info:
                url = str(info.get("url") or "")
        if self._snowluma and not _is_qq_media_url(url):
            url = ""
        return url or saved_url, reference

    async def _stream_to_file(
        self, url: str, target: Path, max_bytes: int
    ) -> tuple[int, str]:
        for _ in range(6):
            if self._snowluma and not _is_qq_media_url(url):
                raise _MediaDownloadSkipped(ADDRESS_SKIPPED)
            async with self._http.stream(
                "GET", url, follow_redirects=False if self._snowluma else httpx.USE_CLIENT_DEFAULT
            ) as response:
                if self._snowluma and response.next_request is not None:
                    url = str(response.next_request.url)
                    continue
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        known_length = int(content_length)
                    except ValueError:
                        known_length = 0
                    if known_length >= max_bytes:
                        raise _MediaDownloadSkipped(SIZE_SKIPPED[2])
                mime = guess_mime(target.name, response.headers.get("content-type"))
                written = 0
                with target.open("wb") as handle:
                    async for chunk in response.aiter_bytes(64 * 1024):
                        written += len(chunk)
                        if written >= max_bytes:
                            raise _MediaDownloadSkipped(SIZE_SKIPPED[2])
                        handle.write(chunk)
                return written, mime
        raise _MediaDownloadSkipped("媒体下载重定向次数过多")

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


def _is_qq_media_url(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        return False
    return (
        url.scheme == "https"
        and (url.host in _QQ_MEDIA_HOSTS or bool(_QQ_FILE_CDN.fullmatch(url.host or "")))
        and url.port in (None, 443)
        and not url.userinfo
        and "\\" not in value
        and not any(character.isspace() for character in value)
    )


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
