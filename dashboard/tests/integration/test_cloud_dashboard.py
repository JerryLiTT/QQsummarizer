from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import hash_password
from app.database.models import User
from app.main import create_app
from app.services.config_service import ConfigService


class Loopback:
    def __init__(self, *_args):
        self.refreshed = 0
        self.screen_fetches = 0
        self.groups = [{"group_id": "123456", "title": "样例群", "discovered_at": 1796108400}]

    def close(self):
        pass

    def snapshot(self, **_params):
        return {
            "groups": self.groups, "jobs": [], "next_before_id": None,
            "enabled": True, "model": {"interface": "codex", "name": "example"},
            "defaults": {"enabled": True, "interval_minutes": 60, "delivery": "archive"},
            "overrides": {},
        }

    def json(self, method, path, **kwargs):
        if path == "/status.json":
            return {"state": "logged_in"}
        if method == "POST" and path == "/summary/roster/refresh":
            self.refreshed += 1
            return {"ok": True}
        assert path == "/summary/roster"
        return {"groups": self.groups, "settings": {"enabled": True, "interval_minutes": 15}}

    def raw(self, method, path, **kwargs):
        if path == "/status.json":
            return httpx.Response(200, json=self.json(method, path))
        if not kwargs.get("administrator", True) and kwargs.get("authorization") != "Basic example":
            return httpx.Response(401, headers={"WWW-Authenticate": "Basic realm=QQ"})
        if path == "/summary/roster":
            return httpx.Response(200, json=self.json(method, path))
        assert path == "/screen.png"
        self.screen_fetches += 1
        return httpx.Response(200, content=b"example", headers={"Content-Type": "image/png"})


@pytest.fixture
def dashboard_settings(tmp_path, monkeypatch):
    monkeypatch.setattr("app.lifespan.CloudClient", Loopback)
    return Settings(
        _env_file=None, data_dir=tmp_path / "data", log_dir=tmp_path / "logs",
        cloud_mode=True, cloud_legacy_password="temporary-password",
        cloud_legacy_certificate=tmp_path / "unused.pem",
        bootstrap_admin_password="temporary-password",
        enable_napcat=False, enable_scheduler=False, microsoft_client_id=None,
    )


def admin_csrf(browser):
    response = browser.post("/login", data={"username": "admin", "password": "temporary-password"},
                            follow_redirects=False, headers={"Origin": "https://testserver"})
    assert response.status_code == 303
    return re.search(r'id="qq-csrf" value="([^"]+)"', browser.get("/console/qq").text).group(1)


def test_cloud_overview_exposes_backfill_status_and_enabled_setting(dashboard_settings, monkeypatch):
    status = {
        "state": "partial", "pending": 2, "errors": 1, "stored": 3,
        "last_run_at": datetime(2026, 12, 1, 11, 30),
    }
    app = create_app(dashboard_settings)
    with TestClient(app, base_url="https://testserver") as browser:
        monkeypatch.setattr(app.state.services, "backfill", SimpleNamespace(status=status))
        admin_csrf(browser)
        overview = browser.get("/").text
        assert 'lang="zh-Hans" data-ui-font="ming"' in overview
        assert "历史补采</dt>" in overview
        browser.cookies.set("qqs_ui_font", "song")
        assert '历史补采</dt>' in browser.get("/").text
        assert browser.get("/api/status").json()["message_backfill"]["enabled"] is False

        monkeypatch.setattr(app.state.services.settings, "enable_napcat", True)
        response = browser.get("/").text
        assert '部分群未补齐' in response
        assert '2026-12-01 19:30:00' in response
        assert '补入 3 条' in response
        assert '/tasks#message-backfill' in response
        assert browser.get("/api/status").json()["message_backfill"] == {
            **status, "last_run_at": "2026-12-01T11:30:00", "enabled": True,
        }

        with app.state.services.db.session() as session:
            ConfigService(session).update({"message_backfill_enabled": False})
        assert '部分群未补齐' not in browser.get("/").text
        assert browser.get("/api/status").json()["message_backfill"]["enabled"] is False


def test_cloud_task_page_filters_backfill_ranges_and_lists_open_tasks_first(dashboard_settings, monkeypatch):
    task = {
        "group_id": "123456", "group_name": "待继续群", "state": "retry",
        "from_at": "2026-11-30T15:00:00", "through_at": "2026-11-30T17:00:00",
        "oldest_at": "2026-11-30T16:30:00", "stored": 7, "retries": 2,
        "error": "历史接口超时", "retry_at": "2026-12-01T11:32:00",
        "updated_at": "2026-12-01T11:30:00",
    }
    tasks = [
        {**task, "group_id": "123457", "group_name": "已完成群", "state": "complete",
         "error": "", "retry_at": None, "updated_at": "2026-12-01T11:40:00"},
        task,
        {**task, "group_id": "123458", "group_name": "前一天的群",
         "through_at": "2026-11-30T15:59:59"},
    ]
    app = create_app(dashboard_settings)
    with TestClient(app, base_url="https://testserver") as browser:
        monkeypatch.setattr(app.state.services, "backfill", SimpleNamespace(tasks=lambda: tasks))
        admin_csrf(browser)
        ming = browser.get("/tasks", params={"start": "2026-12-01", "end": "2026-12-01"})
        assert 'data-ui-font="ming"' in ming.text
        assert "历史补采任务" in ming.text
        assert "待继续群" in ming.text
        browser.cookies.set("qqs_ui_font", "song")
        response = browser.get("/tasks", params={"start": "2026-12-01", "end": "2026-12-01"})
        assert response.status_code == 200
        page = response.text
        assert '历史补采任务' in page
        assert page.index('待继续群') < page.index('已完成群')
        assert '前一天的群' not in page
        assert '历史接口超时' in page
        assert '最早重试 2026-12-01 19:32:00' in page

        page = browser.get("/tasks", params={"group_id": "123456"}).text
        assert '待继续群' in page
        assert '已完成群' not in page


def test_cloud_console_preserves_legacy_auth_and_protects_new_actions(dashboard_settings):
    app = create_app(dashboard_settings)
    login = {"username": "admin", "password": "temporary-password"}
    with TestClient(app, base_url="https://testserver") as browser:
        assert browser.get("/", follow_redirects=False).status_code == 303
        assert browser.get("/login").headers["Referrer-Policy"] == "same-origin"
        assert browser.get("/console/qq/data", follow_redirects=False).status_code == 303
        assert browser.get("/screen.png").status_code == 401
        assert browser.get("/screen.png", headers={"Authorization": "Basic example"}).status_code == 200
        assert browser.get("/act/login", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert browser.post("/login", data=login, headers={"Origin": "https://wrong.invalid"}).status_code == 403
        reply = browser.post("/login", data=login, follow_redirects=False,
                             headers={"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"})
        assert reply.status_code == 303 and "Secure" in reply.headers["Set-Cookie"]
        page = browser.get("/console/qq")
        assert 'id="qq-roster-form"' not in page.text
        assert 'id="qq-roster-form"' in browser.get("/settings").text
        assert browser.get("/console/qq/roster").json()["groups"]
        csrf = re.search(r'id="qq-csrf" value="([^"]+)"', page.text).group(1)
        assert browser.get("/console/qq/data").json()["login"]["state"] == "logged_in"
        assert browser.post("/console/qq/roster-refresh").status_code == 403
        assert browser.post("/console/qq/roster-refresh", data={"csrf_token": csrf}).json()["ok"]
        assert app.state.services.cloud_client.refreshed == 1
        for route in ("/groups", "/summaries", "/tasks", "/ai", "/email"):
            assert browser.get(route).status_code == 200
        with app.state.services.db.session() as session:
            session.add(User(username="viewer", role="viewer", enabled=True,
                             password_hash=hash_password("temporary-viewer")))
        browser.cookies.clear()
        assert browser.post("/login", data={"username": "viewer", "password": "temporary-viewer"},
                            follow_redirects=False).status_code == 303
        assert browser.get("/groups").status_code == 200
        assert browser.get("/console/qq/data").status_code == 403
        assert browser.get("/console/qq/roster").status_code == 403
        assert browser.get("/api/qq-status").status_code == 403


def test_qq_screen_off_persists_across_app_restarts_and_blocks_both_image_routes(dashboard_settings):
    app = create_app(dashboard_settings)
    old_auth = {"Authorization": "Basic example"}
    with TestClient(app, base_url="https://testserver") as browser:
        csrf = admin_csrf(browser)
        assert browser.get("/console/qq/data").json()["screen"] == {
            "enabled": True, "interval_seconds": 5,
        }
        assert browser.get("/console/qq/screen").content == b"example"
        assert browser.get("/screen.png", headers=old_auth).content == b"example"
        disabled = browser.post("/console/qq/screen-settings", headers={"Origin": "https://testserver"},
                                data={"csrf_token": csrf, "enabled": "false", "interval_seconds": "20"})
        assert disabled.status_code == 200
        assert disabled.json() == {"enabled": False, "interval_seconds": 20}
        assert browser.get("/console/qq/data").json()["screen"] == disabled.json()

    restarted = create_app(dashboard_settings)
    with TestClient(restarted, base_url="https://testserver") as browser:
        csrf = admin_csrf(browser)
        status = browser.get("/console/qq/data").json()
        assert status["screen"] == {"enabled": False, "interval_seconds": 20}
        assert status["login"]["state"] == "logged_in"
        assert status["roster"]["groups"][0]["group_id"] == "123456"
        for reply in (browser.get("/console/qq/screen"), browser.get("/screen.png", headers=old_auth)):
            assert reply.status_code == 204
            assert reply.content == b""
            assert "no-store" in reply.headers["Cache-Control"]
        assert restarted.state.services.cloud_client.screen_fetches == 0
        enabled = browser.post("/console/qq/screen-settings", data={
            "csrf_token": csrf, "enabled": "true", "interval_seconds": "2",
        })
        assert enabled.status_code == 200
        assert browser.get("/console/qq/screen").content == b"example"


def test_qq_screen_update_requires_admin_csrf_and_preserves_legacy_challenge(dashboard_settings):
    app = create_app(dashboard_settings)
    route = "/console/qq/screen-settings"
    values = {"enabled": "false", "interval_seconds": "5"}
    with TestClient(app, base_url="https://testserver") as browser:
        assert browser.post(route, data=values, follow_redirects=False).status_code == 303
        assert browser.get("/console/qq/screen", follow_redirects=False).status_code == 303
        csrf = admin_csrf(browser)
        assert browser.post(route, data=values).status_code == 403
        assert browser.post(route, data={**values, "csrf_token": "invalid"}).status_code == 403
        assert browser.post(route, data={**values, "csrf_token": csrf},
                            headers={"Origin": "https://wrong.invalid"}).status_code == 403
        assert browser.post(route, data={**values, "csrf_token": csrf}).status_code == 200
        for headers in ({}, {"Authorization": "Basic incorrect"}):
            reply = browser.get("/screen.png", headers=headers)
            assert reply.status_code == 401
            assert reply.headers["WWW-Authenticate"] == "Basic realm=QQ"
        assert app.state.services.cloud_client.screen_fetches == 0

        with app.state.services.db.session() as session:
            session.add(User(username="viewer", role="viewer", enabled=True,
                             password_hash=hash_password("temporary-viewer")))
        browser.cookies.clear()
        assert browser.post("/login", data={"username": "viewer", "password": "temporary-viewer"},
                            follow_redirects=False).status_code == 303
        viewer_csrf = re.search(r'name="csrf_token" value="([^"]+)"', browser.get("/groups").text).group(1)
        assert browser.post(route, data={**values, "csrf_token": viewer_csrf}).status_code == 403
        assert browser.get("/console/qq/screen").status_code == 403


def test_qq_screen_rejects_invalid_settings_without_changing_saved_values(dashboard_settings):
    with TestClient(create_app(dashboard_settings), base_url="https://testserver") as browser:
        csrf = admin_csrf(browser)
        route = "/console/qq/screen-settings"
        values = {"csrf_token": csrf, "enabled": "true", "interval_seconds": "300"}
        assert browser.post(route, data=values).status_code == 200
        for invalid in ({"interval_seconds": "1"}, {"interval_seconds": "301"},
                        {"interval_seconds": "2.5"}, {"interval_seconds": ""}, {"enabled": "other"}):
            assert browser.post(route, data={**values, **invalid}).status_code == 400
        assert browser.get("/console/qq/data").json()["screen"] == {
            "enabled": True, "interval_seconds": 300,
        }
