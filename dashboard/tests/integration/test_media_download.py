from __future__ import annotations

import json
from pathlib import Path

import httpx
from sqlalchemy import select

from app.database.models import MediaFile
from app.media.downloader import MediaDownloader
from app.services.config_service import ConfigService
from tests.support import FakeNapCat, add_media, beijing, create_group

MB = 1024 * 1024


def _add_pending(
    db,
    *,
    size: int = 1024,
    url: str = "https://cdn.example.com/a.jpg",
    filename: str = "a.jpg",
    media_type: str = "image",
    source_reference: str | None = None,
) -> int:
    create_group(db)
    reference = source_reference
    if reference is None:
        reference = json.dumps({"url": url})
    return add_media(
        db,
        "10001",
        "m-media",
        media_type,
        beijing(2026, 10, 3, 10, 5),
        filename=filename,
        size=size,
        status="pending",
        source_reference=reference,
    )


def _downloader(
    db, media_root: Path, handler, *, client: FakeNapCat | None = None
) -> MediaDownloader:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, follow_redirects=True)
    return MediaDownloader(
        db, media_root, client or FakeNapCat(), http_client=http
    )


def _media(db, media_id: int) -> MediaFile:
    with db.session() as session:
        return session.get(MediaFile, media_id)


async def test_successful_download_writes_file_and_updates_record(db, media_root):
    media_id = _add_pending(db)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://cdn.example.com/a.jpg")
        return httpx.Response(
            200,
            content=b"jpeg-bytes",
            headers={"content-type": "image/jpeg"},
        )

    downloader = _downloader(db, media_root, handler)
    assert await downloader.download_one(media_id) is True
    await downloader.close()

    media = _media(db, media_id)
    assert media.download_status == "downloaded"
    assert media.size_bytes == len(b"jpeg-bytes")
    assert media.mime_type == "image/jpeg"
    assert media.stored_filename
    assert media.local_path.startswith("10001/202610/")

    target = media_root / media.local_path
    assert target.read_bytes() == b"jpeg-bytes"
    assert list(media_root.rglob("*.part")) == []


async def test_http_error_marks_failed_and_cleans_partial_file(db, media_root):
    media_id = _add_pending(db)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"unavailable")

    downloader = _downloader(db, media_root, handler)
    assert await downloader.download_one(media_id) is False
    await downloader.close()

    media = _media(db, media_id)
    assert media.download_status == "failed"
    assert media.local_path == ""
    assert "503" in media.download_error or "HTTPStatusError" in media.download_error
    assert list(media_root.rglob("*.part")) == []


async def test_missing_download_url_marks_failed(db, media_root):
    media_id = _add_pending(
        db, media_type="image", source_reference=json.dumps({"file": ""})
    )
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"x")

    downloader = _downloader(db, media_root, handler)
    assert await downloader.download_one(media_id) is False
    await downloader.close()

    assert called is False
    media = _media(db, media_id)
    assert media.download_status == "failed"
    assert media.download_error == "无法从 NapCat 获取媒体下载地址"


async def test_media_at_size_limit_is_skipped_without_request(db, media_root):
    media_id = _add_pending(db, size=100 * MB)
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"x")

    downloader = _downloader(db, media_root, handler)
    assert await downloader.download_one(media_id) is False
    await downloader.close()

    assert called is False
    media = _media(db, media_id)
    assert media.download_status == "skipped"
    assert "跳过" in media.download_error


async def test_content_length_at_limit_is_skipped(db, media_root):
    media_id = _add_pending(db)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"",
            headers={"content-length": str(100 * MB)},
        )

    downloader = _downloader(db, media_root, handler)
    assert await downloader.download_one(media_id) is False
    await downloader.close()

    media = _media(db, media_id)
    assert media.download_status == "skipped"
    assert list(media_root.rglob("*.part")) == []


async def test_stream_larger_than_limit_is_skipped(db, media_root):
    media_id = _add_pending(db)
    with db.session() as session:
        ConfigService(session).update({"media_max_file_bytes": 10})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"0123456789ABCDEF")

    downloader = _downloader(db, media_root, handler)
    assert await downloader.download_one(media_id) is False
    await downloader.close()

    media = _media(db, media_id)
    assert media.download_status == "skipped"
    assert list(media_root.rglob("*.part")) == []
    assert list(media_root.rglob("*.jpg")) == []


async def test_process_pending_only_handles_pending_rows(db, media_root):
    pending_id = _add_pending(db)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data", headers={"content-type": "image/png"})

    downloader = _downloader(db, media_root, handler)
    assert await downloader.process_pending() == 1
    await downloader.close()

    assert _media(db, pending_id).download_status == "downloaded"
    with db.session() as session:
        statuses = list(session.scalars(select(MediaFile.download_status)))
    assert statuses == ["downloaded"]

    # Nothing pending left, so a second pass is a no-op.
    downloader = _downloader(db, media_root, handler)
    assert await downloader.process_pending() == 0
    await downloader.close()


async def test_delete_file_refuses_paths_outside_media_root(db, media_root):
    outside = media_root.parent / "escape.bin"
    outside.write_bytes(b"secret")
    media_id = add_media(
        db,
        "10001",
        "m-out",
        "file",
        beijing(2026, 10, 3, 10, 5),
        status="downloaded",
        local_path="../escape.bin",
    )

    downloader = MediaDownloader(db, media_root, FakeNapCat())
    assert downloader.delete_file(_media(db, media_id)) is False
    await downloader.close()
    assert outside.exists()


async def test_delete_file_removes_file_inside_media_root(db, media_root):
    target = media_root / "10001" / "202610" / "a.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"data")
    media_id = add_media(
        db,
        "10001",
        "m-in",
        "file",
        beijing(2026, 10, 3, 10, 5),
        status="downloaded",
        local_path="10001/202610/a.bin",
    )

    downloader = MediaDownloader(db, media_root, FakeNapCat())
    assert downloader.delete_file(_media(db, media_id)) is True
    await downloader.close()
    assert not target.exists()
