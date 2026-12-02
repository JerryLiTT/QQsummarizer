from __future__ import annotations

import os
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import SessionSigner, hash_password
from app.database.models import User
from app.dependencies import LoginRequired
from app.web.routes import settings as settings_routes
from app.web.routes import summaries as summaries_routes
from app.web.routes import users as users_routes
from app.web.utils import WEB_DIR


def _user(db, username: str, role: str) -> tuple[int, int]:
    with db.session() as session:
        user = User(
            username=username,
            password_hash=hash_password("secret-pass"),
            role=role,
            session_version=1,
        )
        session.add(user)
        session.flush()
        return user.id, user.session_version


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


def _client(db, tmp_path, signer: SessionSigner) -> TestClient:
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


def _cookie(signer: SessionSigner, user_id: int, username: str, role: str, version: int = 1):
    token, data = signer.issue(
        user_id=user_id, username=username, role=role, session_version=version
    )
    return token, data


def test_readonly_can_view_but_not_change_settings(db, tmp_path):
    user_id, version = _user(db, "viewer", "readonly")
    signer = SessionSigner(os.urandom(32), 12)
    token, data = _cookie(signer, user_id, "viewer", "readonly", version)
    client = _client(db, tmp_path, signer)
    client.cookies.set("qqs_session", token, path="/")

    page = client.get("/settings")
    assert page.status_code == 200
    assert "viewer" in page.text

    blocked = client.post("/settings", data={"qq_default_recipient": "999"})
    assert blocked.status_code == 403
    assert "需要管理员权限" in blocked.text

    blocked_qq = client.post(
        "/summaries/1/send-qq", data={"recipient": "123456"}
    )
    assert blocked_qq.status_code == 403

    assert client.get("/users").status_code == 403
    assert client.post("/users", data={"username": "hacker"}).status_code == 403
    with db.session() as session:
        from app.database.repositories import system as system_repo

        assert system_repo.get_user_by_name(session, "hacker") is None


def test_admin_still_requires_csrf_token(db, tmp_path):
    user_id, version = _user(db, "boss", "admin")
    signer = SessionSigner(os.urandom(32), 12)
    token, data = _cookie(signer, user_id, "boss", "admin", version)
    client = _client(db, tmp_path, signer)
    client.cookies.set("qqs_session", token, path="/")

    assert client.get("/users").status_code == 200

    no_csrf = client.post("/settings", data={"qq_default_recipient": "999"})
    assert no_csrf.status_code == 403
    assert "CSRF" in no_csrf.text

    with_csrf = client.post(
        "/settings",
        data={
            "csrf_token": data.csrf_token,
            "default_timezone": "Asia/Shanghai",
            "deepseek_url": "https://chat.deepseek.com/",
            "doubao_url": "https://www.doubao.com/chat/",
            "qq_default_recipient": "999",
            "media_cleanup_trigger_ratio": "0.9",
            "media_cleanup_target_ratio": "0.8",
        },
    )
    assert with_csrf.status_code == 303
    with db.session() as session:
        from app.services.config_service import ConfigService

        assert ConfigService(session).get_str("qq_default_recipient") == "999"


def test_session_is_rejected_after_version_change(db, tmp_path):
    user_id, version = _user(db, "viewer", "readonly")
    signer = SessionSigner(os.urandom(32), 12)
    token, _ = _cookie(signer, user_id, "viewer", "readonly", version)
    client = _client(db, tmp_path, signer)
    client.cookies.set("qqs_session", token, path="/")
    assert client.get("/settings").status_code == 200

    with db.session() as session:
        user = session.get(User, user_id)
        user.session_version = 2
        user.enabled = False

    response = client.get("/settings")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
