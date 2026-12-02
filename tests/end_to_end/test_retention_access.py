"""End-to-end scenarios 17, 18 and 19 from the spec.

Media quota enforcement and retention run against a real SQLite database and a
real media directory. The access-control scenario builds the same server-side
routers used by the admin panel and checks that read-only users cannot mutate
settings or trigger sends.
"""

from __future__ import annotations

import os
from datetime import timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.security import SessionSigner, hash_password
from app.core.timezone import now_utc
from app.database.models import MediaFile, Message, Summary, User
from app.database.repositories import messages as messages_repo
from app.dependencies import LoginRequired
from app.media.downloader import MediaDownloader
from app.media.quota_manager import QuotaManager
from app.services.config_service import ConfigService
from app.services.retention_service import RetentionService
from app.web.routes import settings as settings_routes
from app.web.routes import summaries as summaries_routes
from app.web.routes import users as users_routes
from app.web.utils import WEB_DIR
from tests.support import (
    FakeNapCat,
    add_media,
    add_message,
    add_summary,
    beijing,
    create_group,
    set_configs,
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


def test_case17_quota_deletes_oldest_media_until_target(db, media_root):
    create_group(db)
    for index in range(10):
        _add_downloaded(db, media_root, index)
    set_configs(
        db,
        {
            "media_quota_bytes": 1000,
            "media_cleanup_trigger_ratio": 0.9,
            "media_cleanup_target_ratio": 0.8,
            "disk_min_free_bytes": 0,
        },
    )
    quota = QuotaManager(db, media_root, MediaDownloader(db, media_root, FakeNapCat()))

    result = quota.enforce()

    assert result["deleted"] == 2
    assert result["freed_bytes"] == 200
    with db.session() as session:
        rows = list(session.scalars(select(MediaFile).order_by(MediaFile.id)))
        assert messages_repo.media_size_total(session) == 800
    assert [row.download_status for row in rows[:2]] == ["deleted", "deleted"]
    assert all(row.download_status == "downloaded" for row in rows[2:])
    assert not (media_root / "10001/202610/f0.bin").exists()
    assert not (media_root / "10001/202610/f1.bin").exists()
    assert (media_root / "10001/202610/f9.bin").exists()


async def test_case18_retention_keeps_recalled_messages_and_summaries(
    db, media_root, log_dir
):
    create_group(db)
    old = now_utc() - timedelta(days=120)
    recent = now_utc() - timedelta(days=1)
    add_message(db, "10001", "old-normal", "过期普通消息", old)
    add_message(db, "10001", "old-recalled", "过期撤回原文", old, recalled=True)
    add_message(db, "10001", "recent", "最近消息", recent)
    add_summary(db, "10001", old, old + timedelta(hours=1), short="永久总结")

    service = RetentionService(
        db,
        quota=QuotaManager(
            db, media_root, MediaDownloader(db, media_root, FakeNapCat())
        ),
        log_dir=log_dir,
    )

    result = await service.run()

    assert result["deleted_messages"] == 1
    with db.session() as session:
        ids = set(session.scalars(select(Message.message_id)))
        assert "old-normal" not in ids
        assert "old-recalled" in ids
        assert "recent" in ids
        assert len(list(session.scalars(select(Summary)))) == 1
        assert ConfigService(session).get_str("last_retention_run") != ""


def _quota_status() -> dict:
    return {
        "used_bytes": 0,
        "quota_bytes": 180 * 1024**3,
        "usage_ratio": 0.0,
        "trigger_ratio": 0.9,
        "target_ratio": 0.8,
        "trigger_bytes": 0,
        "target_bytes": 0,
        "disk_free_bytes": 1024**3,
        "disk_total_bytes": 2 * 1024**3,
        "disk_min_free_bytes": 0,
        "disk_pressure": False,
    }


def _web_client(db, tmp_path, signer: SessionSigner) -> TestClient:
    settings = Settings(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        host="127.0.0.1",
        port=8080,
    )
    app = FastAPI()
    app.state.services = SimpleNamespace(
        settings=settings,
        db=db,
        sessions=signer,
        quota=SimpleNamespace(status=_quota_status),
    )
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    @app.exception_handler(LoginRequired)
    async def login_required(request, exc):  # type: ignore[no-untyped-def]
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse(url="/login", status_code=303)

    app.include_router(settings_routes.router)
    app.include_router(summaries_routes.router)
    app.include_router(users_routes.router)
    return TestClient(app, follow_redirects=False)


def test_case19_readonly_user_cannot_change_settings_or_send(db, tmp_path):
    with db.session() as session:
        user = User(
            username="viewer",
            password_hash=hash_password("secret-pass"),
            role="readonly",
            session_version=1,
        )
        session.add(user)
        session.flush()
        user_id, version = user.id, user.session_version

    signer = SessionSigner(os.urandom(32), 12)
    token, _data = signer.issue(
        user_id=user_id, username="viewer", role="readonly", session_version=version
    )
    client = _web_client(db, tmp_path, signer)
    client.cookies.set("qqs_session", token, path="/")

    assert client.get("/settings").status_code == 200
    assert client.post("/settings", data={"qq_default_recipient": "999"}).status_code == 403
    assert (
        client.post("/summaries/1/send-qq", data={"recipient": "123456"}).status_code
        == 403
    )
    assert client.get("/users").status_code == 403

    with db.session() as session:
        assert ConfigService(session).get_str("qq_default_recipient") == ""
