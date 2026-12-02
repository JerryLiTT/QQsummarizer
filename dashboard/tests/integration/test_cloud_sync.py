from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, select

from app.core.security import SessionSigner
from app.database.database import Database, sqlite_url_for
from app.database.models import Group, Summary, SummaryTask
from app.database.repositories import summaries as summary_repo
from app.scheduler.recovery import recover_on_startup
from app.senders.email.digest_builder import build_group_digest
from app.web.routes import groups as groups_routes
from app.web.routes import tasks as tasks_routes
from tests.integration.test_web_auth import _client, _cookie, _user


START = 1796054400
END = START + 3600


def job(job_id: int, *, state: str = "archived", delivery: str = "archive", is_auto: bool = True):
    finished = state in ("archived", "sent")
    return {
        "id": job_id,
        "group_id": "12345",
        "start": START + job_id * 3600,
        "end": END + job_id * 3600,
        "state": state,
        "message_count": 3,
        "attempts": 1,
        "note": "",
        "next_at": None,
        "is_auto": is_auto,
        "delivery": delivery,
        "revision": 1,
        "result": {
            "short_summary": f"Summary {job_id}",
            "long_summary": f"Long summary {job_id}",
            "focus_points": [],
        } if finished else None,
        "rendered": f"Service result {job_id}" if finished else "",
    }


class Worker:
    def __init__(self, rows, *, page_size=100, revision_page_size=10):
        self.rows = {row["id"]: row for row in rows}
        self.page_size = page_size
        self.revision_page_size = revision_page_size
        self.overrides = {"12345": {"interval_minutes": 120, "focus": ["作业"]}}
        self.snapshots: list[tuple[int | None, int | None]] = []
        self.actions: list[tuple[str, dict]] = []
        self.previous_results: dict[int, list[dict]] = {}
        self.omit_job = False

    def snapshot(self, *, before_id=None, job_id=None, before_revision=None, limit=100):
        self.snapshots.append((before_id, job_id))
        limit = min(limit, self.page_size)
        if job_id is not None:
            history = [
                item for item in self.previous_results.get(job_id, [])
                if before_revision is None or item["revision"] < before_revision
            ]
            cursor = history[self.revision_page_size - 1]["revision"] if len(history) > self.revision_page_size else None
            rows = [
                {
                    **self.rows[job_id],
                    "previous_results": history[:self.revision_page_size],
                    "next_before_revision": cursor,
                }
            ] if job_id in self.rows else []
        else:
            rows = [
                self.rows[key] for key in sorted(self.rows, reverse=True)
                if before_id is None or key < before_id
            ]
        return {
            "groups": [{"group_id": "12345", "title": "云端群", "discovered_at": START}],
            "defaults": {
                "enabled": False,
                "interval_minutes": 60,
                "focus": [],
                "instructions": "默认提示词",
            },
            "overrides": self.overrides,
            "enabled": True,
            "model": {"interface": "pi", "name": "example-model"},
            "jobs": rows[:limit],
            "next_before_id": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    def set_rule(self, group_id, rule):
        self.overrides[group_id] = rule
        return {"ok": True, "rule": rule}

    def job_action(self, action, **fields):
        self.actions.append((action, fields))
        if action == "run_due":
            return {"ok": True}
        if action in ("regenerate", "enqueue"):
            job_id = max(self.rows, default=0) + 1
            self.rows[job_id] = job(job_id, state="pending_fetch", is_auto=False)
            return {"ok": True, "job": self.rows[job_id]}
        job_id = fields["job_id"]
        row = self.rows[job_id]
        row["state"] = "fetch_retry" if action == "retry" else "cancelled"
        if self.omit_job:
            return {"ok": True, "job_id": job_id}
        return {"ok": True, "job": row}


async def test_first_sync_imports_all_pages_and_preserves_local_versions(db):
    from app.cloud_sync import CloudSync

    start = datetime.fromtimestamp(START + 12 * 3600, tz=timezone.utc).replace(tzinfo=None)
    end = datetime.fromtimestamp(END + 12 * 3600, tz=timezone.utc).replace(tzinfo=None)
    with db.session() as session:
        session.add(Group(group_id="12345", group_name="本地群", enabled=False, allow_email=True))
        session.flush()
        session.add(Summary(
            group_id="12345",
            period_start=start,
            period_end=end,
            version=1,
            short_summary="Original desktop result",
        ))
    delivered: list[int] = []

    async def deliver(summary_id):
        delivered.append(summary_id)

    worker = Worker([job(7), job(12)], page_size=1)
    cloud = CloudSync(db, worker, after_summary=deliver)
    await cloud.sync()
    await CloudSync(db, worker, after_summary=deliver).sync()

    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "12345"))
        assert group.group_name == "云端群"
        assert not group.enabled
        assert group.allow_email
        assert not group.summary_enabled
        assert group.summary_period_minutes == 120
        assert group.cloud_rule_json == {
            "enabled": False,
            "interval_minutes": 120,
            "focus": ["作业"],
            "instructions": "默认提示词",
        }
        rows = list(session.scalars(select(Summary).order_by(Summary.id)))
        assert [row.short_summary for row in rows] == [
            "Original desktop result", "Summary 12", "Summary 7",
        ]
        assert [row.cloud_job_id for row in rows] == [None, 12, 7]
        assert rows[1].version == 2
        assert [row.cloud_archive_only for row in rows] == [False, True, True]
        assert rows[-1].source_message_count == 3
        task = session.get(SummaryTask, rows[1].summary_task_id)
        assert task.cloud_job_id == 12
        assert task.cloud_state == "archived"
    assert delivered == []
    assert worker.snapshots == [(None, None), (12, None), (None, None)]


async def test_regenerated_cloud_result_preserves_previous_revision(db):
    from app.cloud_sync import CloudSync

    worker = Worker([job(1)])
    cloud = CloudSync(db, worker)
    await cloud.sync()
    worker.rows[1].update(revision=2, result={
        "short_summary": "Regenerated summary",
        "long_summary": "Regenerated details",
        "focus_points": [],
    })
    await cloud.sync()
    await cloud.sync()

    with db.session() as session:
        rows = list(session.scalars(select(Summary).order_by(Summary.version)))
        assert [(row.cloud_revision, row.short_summary) for row in rows] == [
            (1, "Summary 1"), (2, "Regenerated summary"),
        ]
        assert len({row.summary_task_id for row in rows}) == 1


async def test_revision_gap_downloads_previous_cloud_archive(db):
    from app.cloud_sync import CloudSync

    worker = Worker([job(1)], revision_page_size=1)
    worker.rows[1]["revision"] = 3
    worker.previous_results[1] = [
        {"revision": 2, "result": None, "rendered": "Second result"},
        {"revision": 1, "result": None, "rendered": "First result"},
    ]
    cloud = CloudSync(db, worker)
    await cloud.sync()
    await cloud.sync()
    with db.session() as session:
        rows = list(session.scalars(select(Summary).order_by(Summary.version)))
        assert [(row.cloud_revision, row.short_summary) for row in rows] == [
            (1, "First result"), (2, "Second result"), (3, "Summary 1"),
        ]
    assert worker.snapshots.count((None, 1)) == 2


async def test_old_active_job_refreshes_and_only_new_unsent_automatic_results_deliver(db):
    from app.cloud_sync import CloudSync

    delivered: list[int] = []

    async def deliver(summary_id):
        delivered.append(summary_id)

    worker = Worker([job(1, state="ai_retry"), job(2)], page_size=1)
    cloud = CloudSync(db, worker, after_summary=deliver)
    await cloud.sync()
    worker.rows.update({1: job(1), 3: job(3, state="sent", delivery="private"),
                        4: job(4, is_auto=False)})
    await cloud.sync()
    await cloud.sync()
    with db.session() as session:
        rows = {row.cloud_job_id: row for row in session.scalars(select(Summary))}
        assert set(rows) == {1, 2, 3, 4}
        assert rows[1].cloud_archive_only
        assert rows[2].cloud_archive_only
        assert rows[3].cloud_archive_only
        assert rows[4].cloud_archive_only
        assert delivered == [rows[1].id]
        group = session.scalar(select(Group).where(Group.group_id == "12345"))
        assert group.enabled
        assert not group.qq_send_enabled
        assert not group.allow_email
    assert (None, 1) in worker.snapshots


async def test_rule_and_mutation_responses_update_cached_rows(db):
    from app.cloud_sync import CloudSync

    worker = Worker([job(1, state="fetch_blocked"), job(2)], page_size=1)
    cloud = CloudSync(db, worker)
    await cloud.sync()

    await cloud.set_rule("12345", {
        "enabled": True,
        "interval_minutes": 180,
        "focus": ["课程", "活动"],
        "instructions": "",
    })
    await cloud.job_action("retry", job_id=1)
    worker.omit_job = True
    await cloud.job_action("cancel", job_id=1)

    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "12345"))
        assert group.summary_enabled
        assert group.summary_period_minutes == 180
        assert group.cloud_rule_json["instructions"] == ""
        assert group.cloud_rule_json["focus"] == ["课程", "活动"]
        task = session.scalar(select(SummaryTask).where(SummaryTask.cloud_job_id == 1))
        assert task.cloud_state == "cancelled"
        assert task.status == "cancelled"


async def test_desktop_views_render_cloud_archive_and_protect_worker_controls(db, tmp_path):
    from app.cloud_sync import CloudSync

    worker = Worker([job(1, state="fetch_blocked"), job(2)])
    cloud = CloudSync(db, worker)
    await cloud.sync()
    signer = SessionSigner(os.urandom(32), 12)
    admin_id, version = _user(db, "operator", "admin")
    viewer_id, viewer_version = _user(db, "viewer", "readonly")
    admin_token, admin_session = _cookie(signer, admin_id, "operator", "admin", version)
    viewer_token, viewer_session = _cookie(signer, viewer_id, "viewer", "readonly", viewer_version)
    client = _client(db, tmp_path, signer)
    client.app.state.services.cloud_sync = cloud
    client.app.include_router(groups_routes.router)
    client.app.include_router(tasks_routes.router)
    with db.session() as session:
        group_id = session.scalar(select(Group.id))
        task_id = session.scalar(select(SummaryTask.id).where(SummaryTask.cloud_job_id == 1))
        summary_id = session.scalar(select(Summary.id).where(Summary.cloud_job_id == 2))

    rule_path = f"/groups/{group_id}/cloud-rule"
    retry_path = f"/tasks/{task_id}/retry"
    enqueue_path = f"/groups/{group_id}/summarize"
    client.cookies.set("qqs_session", viewer_token, path="/")
    assert "默认提示词" in client.get(f"/groups/{group_id}").text
    assert "拉取受阻" in client.get("/tasks").text
    assert "Long summary 2" in client.get(f"/summaries/{summary_id}").text
    assert client.post(rule_path, data={"csrf_token": viewer_session.csrf_token}).status_code == 403
    assert client.post(retry_path, data={"csrf_token": viewer_session.csrf_token}).status_code == 403
    assert worker.actions == []

    client.cookies.set("qqs_session", admin_token, path="/")
    assert client.post(rule_path).status_code == 403
    csrf_data = {"csrf_token": admin_session.csrf_token}
    response = client.post(rule_path, data={
        **csrf_data, "interval_minutes": "90", "focus": "作业", "instructions": "默认提示词",
    })
    assert response.status_code == 303
    assert "instructions" not in worker.overrides["12345"]
    response = client.post(rule_path, data={
        **csrf_data,
        "enabled": "1",
        "interval_minutes": "90",
        "focus": "作业\r\n考试",
        "instructions": "自定义提示词",
    })
    assert response.status_code == 303
    assert worker.overrides["12345"] == {
        "enabled": True,
        "interval_minutes": 90,
        "focus": ["作业", "考试"],
        "instructions": "自定义提示词",
    }
    assert client.post(retry_path, data=csrf_data).status_code == 303
    assert client.post(f"/tasks/{task_id}/cancel", data=csrf_data).status_code == 303
    assert client.post("/tasks/enqueue", data=csrf_data).status_code == 303
    assert client.post(enqueue_path, data={
        **csrf_data, "period_start": "2026-12-01T09:00", "period_end": "2026-12-01T10:00",
    }).status_code == 303
    assert client.post(f"/summaries/{summary_id}/regenerate", data=csrf_data).status_code == 303
    assert [action for action, _ in worker.actions] == [
        "retry", "cancel", "run_due", "enqueue", "regenerate",
    ]
    assert worker.actions[0][1] == {"job_id": 1}
    assert worker.actions[3][1]["group_id"] == "12345"
    assert worker.actions[-1][1] == {"job_id": 2}


async def test_desktop_scheduling_and_recovery_leave_cloud_queue_to_worker(db):
    from app.cloud_sync import CloudSync

    cloud = CloudSync(db, Worker([job(1, state="generating"), job(2, state="pending_fetch")]))
    await cloud.sync()
    with db.session() as session:
        assert summary_repo.claim_next_task(session) is None

    assert recover_on_startup(db)["summary_tasks"] == 0
    with db.session() as session:
        current = session.scalar(select(SummaryTask).where(SummaryTask.cloud_job_id == 1))
        assert current.status == "running"


async def test_automatic_email_excludes_cloud_history_available_to_manual_delivery(db):
    from app.cloud_sync import CloudSync

    cloud = CloudSync(db, Worker([job(1)]))
    await cloud.sync()
    with db.session() as session:
        summary = session.scalar(select(Summary))
        group = session.scalar(select(Group))
        args = (session, group, summary.period_start, summary.period_end)
        auto = build_group_digest(*args)
        assert auto.summaries == []
        manual = build_group_digest(*args, include_cloud_archive=True)
        assert manual.summaries == [summary]
        assert manual.message_count == 3
        assert manual.active


async def test_new_archive_can_enter_explicitly_enabled_automatic_email(db):
    from app.cloud_sync import CloudSync

    async def delivery_callback(summary_id):
        pass

    worker = Worker([job(1, state="generating")])
    cloud = CloudSync(db, worker, after_summary=delivery_callback)
    await cloud.sync()
    with db.session() as session:
        group = session.scalar(select(Group))
        group.allow_email = True
    worker.rows[1] = job(1)
    await cloud.sync()
    with db.session() as session:
        summary = session.scalar(select(Summary))
        group = session.scalar(select(Group))
        digest = build_group_digest(session, group, summary.period_start, summary.period_end)
        assert digest.active
        assert digest.summaries == [summary]


def test_cloud_migration_preserves_existing_desktop_rows(tmp_path):
    root = Path(__file__).resolve().parents[2]
    db = Database(sqlite_url_for(tmp_path / "prebridge.sqlite3"))
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "app/database/migrations"))
    config.set_main_option("sqlalchemy.url", db.url)
    config.attributes["configure_logger"] = False
    try:
        command.upgrade(config, "b41c7d9e2a10")
        with db.engine.begin() as connection:
            groups = Table("groups", MetaData(), autoload_with=connection)
            connection.execute(groups.insert().values(
                group_id="321",
                group_name="Local group",
                enabled=True,
                summary_enabled=True,
                summary_period_minutes=30,
                priority=100,
                include_self_messages=False,
                qq_send_enabled=True,
                allow_email=True,
                created_at=datetime(2026, 11, 1),
                updated_at=datetime(2026, 11, 1),
            ))
        db.run_migrations()
        with db.session() as session:
            group = session.scalar(select(Group).where(Group.group_id == "321"))
            assert group.group_name == "Local group"
            assert group.summary_period_minutes == 30
            assert group.cloud_rule_json is None
    finally:
        db.dispose()
