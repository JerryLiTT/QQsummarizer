from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.database.database import Database
from app.database.models import MediaFile
from app.database.repositories import messages as messages_repo
from app.media.downloader import MediaDownloader
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)


class QuotaManager:
    def __init__(
        self, db: Database, media_root: Path, downloader: MediaDownloader
    ) -> None:
        self._db = db
        self._root = media_root
        self._downloader = downloader

    def status(self) -> dict[str, Any]:
        with self._db.session() as session:
            config = ConfigService(session)
            quota = config.get_int("media_quota_bytes")
            trigger = config.get_float("media_cleanup_trigger_ratio")
            target = config.get_float("media_cleanup_target_ratio")
            min_free = config.get_int("disk_min_free_bytes")
            used = messages_repo.media_size_total(session)
        try:
            disk = shutil.disk_usage(self._root)
            free = disk.free
            total = disk.total
        except OSError:
            free = total = 0
        return {
            "used_bytes": used,
            "quota_bytes": quota,
            "usage_ratio": (used / quota) if quota else 0.0,
            "trigger_ratio": trigger,
            "target_ratio": target,
            "trigger_bytes": int(quota * trigger),
            "target_bytes": int(quota * target),
            "disk_free_bytes": free,
            "disk_total_bytes": total,
            "disk_min_free_bytes": min_free,
            "disk_pressure": free < min_free if free else False,
        }

    def enforce(self) -> dict[str, Any]:
        status = self.status()
        quota = int(status["quota_bytes"])
        if quota <= 0:
            return {"deleted": 0, "reason": "配额未配置", **status}
        usage = int(status["used_bytes"])
        target_bytes = int(status["target_bytes"])
        trigger_bytes = int(status["trigger_bytes"])
        need_cleanup = usage >= trigger_bytes or bool(status["disk_pressure"])
        if not need_cleanup:
            return {"deleted": 0, "reason": "", **status}

        deleted = 0
        freed = 0
        with self._db.session() as session:
            rows = list(
                session.scalars(
                    select(MediaFile)
                    .where(
                        MediaFile.download_status == "downloaded",
                        MediaFile.local_path != "",
                    )
                    .order_by(MediaFile.message_time, MediaFile.id)
                )
            )
            for media in rows:
                current_usage = usage - freed
                if current_usage <= target_bytes and not status["disk_pressure"]:
                    break
                if not self._downloader.delete_file(media):
                    continue
                freed += int(media.size_bytes or 0)
                media.download_status = "deleted"
                media.download_error = "媒体配额清理"
                media.local_path = ""
                media.stored_filename = ""
                deleted += 1
                session.flush()
        if deleted:
            logger.info(
                "媒体清理完成：删除 %s 个文件，释放 %s 字节", deleted, freed
            )
        return {"deleted": deleted, "freed_bytes": freed, "reason": "quota", **self.status()}

    def delete_older_than(self, cutoff) -> int:
        deleted = 0
        with self._db.session() as session:
            rows = list(
                session.scalars(
                    select(MediaFile).where(
                        MediaFile.download_status.in_(["downloaded", "pending", "failed"]),
                        MediaFile.message_time.is_not(None),
                        MediaFile.message_time < cutoff,
                    )
                )
            )
            for media in rows:
                if media.download_status == "downloaded" and media.local_path:
                    if not self._downloader.delete_file(media):
                        continue
                media.download_status = "deleted"
                media.download_error = "超过保留期限"
                media.local_path = ""
                media.stored_filename = ""
                deleted += 1
        return deleted

    def remove_file_for_record(self, media: MediaFile) -> bool:
        """Delete on disk, then mark the record, keeping file/database consistent."""
        if media.local_path and not self._downloader.delete_file(media):
            return False
        media.download_status = "deleted"
        media.download_error = "管理员手动清理媒体"
        media.local_path = ""
        media.stored_filename = ""
        return True
