from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app.database.models import MediaFile
from app.database.repositories import messages as messages_repo
from app.media.downloader import MediaDownloader
from app.media.quota_manager import QuotaManager
from app.services.config_service import ConfigService
from tests.support import FakeNapCat, add_media, beijing, create_group


def _quota(db, media_root) -> QuotaManager:
    return QuotaManager(
        db, media_root, MediaDownloader(db, media_root, FakeNapCat())
    )


def _add_downloaded(db, media_root, index: int, *, size: int = 100) -> int:
    relative = f"10001/202610/f{index}.bin"
    path = media_root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return add_media(
        db,
        "10001",
        f"m{index}",
        "file",
        beijing(2026, 10, 3, 9, 0) + timedelta(minutes=index),
        filename=f"f{index}.bin",
        size=size,
        status="downloaded",
        local_path=relative,
    )


def test_status_reports_usage_and_thresholds(db, media_root):
    create_group(db)
    _add_downloaded(db, media_root, 0, size=50)
    _add_downloaded(db, media_root, 1, size=50)
    with db.session() as session:
        ConfigService(session).update(
            {
                "media_quota_bytes": 1000,
                "media_cleanup_trigger_ratio": 0.9,
                "media_cleanup_target_ratio": 0.8,
                "disk_min_free_bytes": 0,
            }
        )
    status = _quota(db, media_root).status()
    assert status["used_bytes"] == 100
    assert status["quota_bytes"] == 1000
    assert status["usage_ratio"] == 0.1
    assert status["trigger_bytes"] == 900
    assert status["target_bytes"] == 800
    assert status["disk_pressure"] is False


def test_enforce_does_nothing_below_trigger(db, media_root):
    create_group(db)
    _add_downloaded(db, media_root, 0)
    _add_downloaded(db, media_root, 1)
    with db.session() as session:
        ConfigService(session).update(
            {
                "media_quota_bytes": 10000,
                "disk_min_free_bytes": 0,
            }
        )
    result = _quota(db, media_root).enforce()
    assert result["deleted"] == 0
    with db.session() as session:
        assert messages_repo.media_size_total(session) == 200


def test_enforce_deletes_oldest_until_target(db, media_root):
    create_group(db)
    ids = [_add_downloaded(db, media_root, index) for index in range(10)]
    with db.session() as session:
        ConfigService(session).update(
            {
                "media_quota_bytes": 1000,
                "media_cleanup_trigger_ratio": 0.9,
                "media_cleanup_target_ratio": 0.8,
                "disk_min_free_bytes": 0,
            }
        )

    result = _quota(db, media_root).enforce()

    assert result["deleted"] == 2
    assert result["freed_bytes"] == 200
    with db.session() as session:
        records = list(
            session.scalars(select(MediaFile).order_by(MediaFile.id))
        )
        assert messages_repo.media_size_total(session) == 800
    assert [record.download_status for record in records[:2]] == ["deleted", "deleted"]
    assert all(record.download_status == "downloaded" for record in records[2:])
    for index in range(2):
        assert not (media_root / f"10001/202610/f{index}.bin").exists()
        assert records[index].local_path == ""
    assert (media_root / "10001/202610/f9.bin").exists()


def test_enforce_under_disk_pressure_clears_downloaded_media(db, media_root):
    create_group(db)
    _add_downloaded(db, media_root, 0)
    _add_downloaded(db, media_root, 1)
    with db.session() as session:
        ConfigService(session).update(
            {
                "media_quota_bytes": 10000,
                "disk_min_free_bytes": 10**18,
            }
        )

    result = _quota(db, media_root).enforce()

    assert result["deleted"] == 2
    with db.session() as session:
        statuses = list(session.scalars(select(MediaFile.download_status)))
    assert statuses == ["deleted", "deleted"]


def test_remove_file_for_record_is_consistent(db, media_root):
    create_group(db)
    media_id = _add_downloaded(db, media_root, 0)
    quota = _quota(db, media_root)

    with db.session() as session:
        media = session.get(MediaFile, media_id)
        assert quota.remove_file_for_record(media) is True
        assert media.download_status == "deleted"
        assert media.local_path == ""
    assert not (media_root / "10001/202610/f0.bin").exists()


def test_remove_file_for_record_refuses_outside_path(db, media_root):
    create_group(db)
    outside = media_root.parent / "outside.bin"
    outside.write_bytes(b"keep")
    media_id = add_media(
        db,
        "10001",
        "m-out",
        "file",
        beijing(2026, 10, 3, 9, 0),
        status="downloaded",
        local_path="../outside.bin",
    )
    quota = _quota(db, media_root)
    with db.session() as session:
        media = session.get(MediaFile, media_id)
        assert quota.remove_file_for_record(media) is False
        assert media.download_status == "downloaded"
    assert outside.exists()
