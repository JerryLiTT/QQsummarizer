from __future__ import annotations

import os
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import SessionSigner, hash_password
from app.database.models import Group, User
from app.web.routes import groups as groups_routes
from app.web.utils import WEB_DIR


def _admin(db):
    with db.session() as session:
        user = User(
            username="boss",
            password_hash=hash_password("secret-pass"),
            role="admin",
            session_version=1,
        )
        session.add(user)
        session.flush()
        return user.id, user.session_version


def _group(db, group_id: str, period: int, first: int):
    with db.session() as session:
        group = Group(
            group_id=group_id,
            group_name=f"group-{group_id}",
            enabled=True,
            summary_enabled=True,
            summary_period_minutes=period,
            daily_first_minutes=first,
        )
        session.add(group)
        session.commit()


def _client(db, tmp_path) -> tuple[TestClient, str]:
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    signer = SessionSigner(os.urandom(32), 12)
    app = FastAPI()
    app.state.services = SimpleNamespace(settings=settings, db=db, sessions=signer)
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
    app.include_router(groups_routes.router)
    client = TestClient(app, follow_redirects=False)
    user_id, version = _admin(db)
    token, data = signer.issue(
        user_id=user_id, username="boss", role="admin", session_version=version
    )
    client.cookies.set("qqs_session", token, path="/")
    return client, data.csrf_token


def test_apply_global_schedule_overwrites_every_group(db, tmp_path):
    _group(db, "1001", 60, 0)
    _group(db, "1002", 30, 300)
    client, csrf = _client(db, tmp_path)

    with db.session() as session:
        from app.services.config_service import ConfigService

        config = ConfigService(session)
        config.update(
            {"default_summary_period": 180, "default_daily_first_time": "09:30"}
        )
        session.commit()

    response = client.post(
        "/groups/schedule", data={"csrf_token": csrf}, follow_redirects=False
    )
    assert response.status_code == 303

    with db.session() as session:
        from app.database.repositories import groups as group_repo

        rows = group_repo.list_groups(session)
        assert len(rows) == 2
        for group in rows:
            assert group.summary_period_minutes == 180
            assert group.daily_first_minutes == 570


def test_group_update_rejects_invalid_daily_first_time(db, tmp_path):
    _group(db, "1001", 60, 0)
    client, csrf = _client(db, tmp_path)
    with db.session() as session:
        from app.database.repositories import groups as group_repo

        group = group_repo.list_groups(session)[0]
        group_id = group.id

    response = client.post(
        f"/groups/{group_id}",
        data={
            "csrf_token": csrf,
            "group_name": "g",
            "summary_period_minutes": "60",
            "daily_first_time": "25:00",
            "priority": "100",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with db.session() as session:
        from app.database.repositories import groups as group_repo

        group = group_repo.list_groups(session)[0]
        assert group.daily_first_minutes == 0


def test_group_update_accepts_valid_daily_first_time(db, tmp_path):
    _group(db, "1001", 60, 0)
    client, csrf = _client(db, tmp_path)
    with db.session() as session:
        from app.database.repositories import groups as group_repo

        group_id = group_repo.list_groups(session)[0].id

    response = client.post(
        f"/groups/{group_id}",
        data={
            "csrf_token": csrf,
            "group_name": "g",
            "summary_period_minutes": "120",
            "daily_first_time": "08:15",
            "priority": "100",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with db.session() as session:
        from app.database.repositories import groups as group_repo

        group = group_repo.list_groups(session)[0]
        assert group.summary_period_minutes == 120
        assert group.daily_first_minutes == 8 * 60 + 15
