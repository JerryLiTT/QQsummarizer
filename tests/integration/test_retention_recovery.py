from __future__ import annotations

import os
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from app.core.timezone import now_utc
from app.database.models import (
    AuditEvent,
    EmailSendTask,
    Message,
    QQSendTask,
    Summary,
    SummaryChunk,
    SummaryTask,
)
from app.database.repositories import system as system_repo
from app.media.downloader import MediaDownloader
from app.media.quota_manager import QuotaManager
from app.scheduler.recovery import UNCERTAIN_NOTE, recover_on_startup
from app.services.config_service import ConfigService
from app.services.retention_service import RetentionService, months_ago
from tests.support import (
    FakeNapCat,
    RecordingNotifier,
    add_media,
    add_message,
    add_subscription,
    add_summary,
    add_summary_task,
    beijing,
    create_group,
)


def _retention(
    db, media_root: Path, log_dir: Path, notifier=None
) -> RetentionService:
    downloader = MediaDownloader(db, media_root, FakeNapCat())
    quota = QuotaManager(db, media_root, downloader)
    return RetentionService(
        db, quota=quota, log_dir=log_dir, notifier=notifier
    )


async def test_retention_deletes_expired_messages_but_keeps_recalls(db, media_root, log_dir):
    create_group(db)
    now = now_utc()
    old = now - timedelta(days=120)
    recent = now - timedelta(days=1)
    add_message(db, "10001", "old-normal", "旧消息", old)
    add_message(db, "10001", "old-recalled", "被撤回旧消息", old, recalled=True)
    add_message(db, "10001", "recent", "新消息", recent)

    result = await _retention(db, media_root, log_dir).run()

    assert result["deleted_messages"] == 1
    with db.session() as session:
        remaining = {row.message_id for row in session.scalars(select(Message))}
        audit = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "retention_cleanup")
        )
        last_run = ConfigService(session).get_str("last_retention_run")
    assert remaining == {"old-recalled", "recent"}
    assert audit is not None
    assert audit.username == "system"
    assert last_run == result["ran_at"]


async def test_retention_deletes_old_tasks_and_media_files(db, media_root, log_dir):
    create_group(db)
    now = now_utc()
    summary_id = add_summary(db, "10001", beijing(2026, 10, 3, 10, 0), beijing(2026, 10, 3, 11, 0))
    subscription_id = add_subscription(db, to=["owner@example.com"])
    old_time = now - timedelta(days=200)
    recent_time = now - timedelta(days=5)

    with db.session() as session:
        summary = session.get(Summary, summary_id)
        summary.created_at = old_time
        session.add(
            QQSendTask(
                summary_id=summary_id,
                recipient_qq="123456",
                status="sent",
                idempotency_key="old-qq",
                created_at=old_time,
            )
        )
        session.add(
            EmailSendTask(
                subscription_id=subscription_id,
                period_start=summary.period_start,
                period_end=summary.period_end,
                subject="旧邮件",
                idempotency_key="old-email",
                created_at=old_time,
            )
        )
        session.add(
            SummaryTask(
                group_id="10001",
                period_start=beijing(2026, 8, 1, 10, 0),
                period_end=beijing(2026, 8, 1, 11, 0),
                status="success",
                is_auto=False,
                created_at=old_time,
            )
        )
        session.add(
            SummaryTask(
                group_id="10001",
                period_start=beijing(2026, 10, 1, 10, 0),
                period_end=beijing(2026, 10, 1, 11, 0),
                status="success",
                is_auto=False,
                created_at=recent_time,
            )
        )

    old_media_id = add_media(
        db,
        "10001",
        "m-old",
        "image",
        now - timedelta(days=120),
        status="downloaded",
        local_path="10001/202606/old.jpg",
        size=100,
    )
    recent_media_id = add_media(
        db,
        "10001",
        "m-new",
        "image",
        now - timedelta(days=1),
        status="downloaded",
        local_path="10001/202610/new.jpg",
        size=100,
    )
    for relative in ("10001/202606/old.jpg", "10001/202610/new.jpg"):
        path = media_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)

    result = await _retention(db, media_root, log_dir).run()

    assert result["deleted_tasks"] == 3
    assert result["deleted_media"] == 1
    assert not (media_root / "10001/202606/old.jpg").exists()
    assert (media_root / "10001/202610/new.jpg").exists()
    with db.session() as session:
        from app.database.models import MediaFile

        old_media = session.get(MediaFile, old_media_id)
        new_media = session.get(MediaFile, recent_media_id)
        qq_tasks = list(session.scalars(select(QQSendTask)))
        email_tasks = list(session.scalars(select(EmailSendTask)))
        summary_tasks = list(session.scalars(select(SummaryTask)))
    assert old_media.download_status == "deleted"
    assert old_media.local_path == ""
    assert old_media.stored_filename == ""
    assert new_media.download_status == "downloaded"
    assert qq_tasks == []
    assert email_tasks == []
    assert len(summary_tasks) == 1
    assert summary_tasks[0].created_at.replace(microsecond=0) == recent_time.replace(
        microsecond=0
    )


async def test_retention_reminds_about_logs_and_runs_once_per_month(
    db, media_root, log_dir
):
    create_group(db)
    notifier = RecordingNotifier()
    stale = log_dir / "qqsummarizer.log.1"
    stale.write_text("old log", encoding="utf-8")
    old_stamp = time.time() - 250 * 86400
    os.utime(stale, (old_stamp, old_stamp))
    fresh = log_dir / "recent.log"
    fresh.write_text("fresh", encoding="utf-8")

    service = _retention(db, media_root, log_dir, notifier)
    result = await service.run()

    assert result["stale_logs"] == [stale.name]
    assert stale.exists()  # logs are never deleted automatically
    assert fresh.exists()
    assert len(notifier.messages) == 1
    assert "日志保留提醒" in notifier.messages[0]
    assert "手动清理" in notifier.messages[0]

    assert await service.run_if_due() is None

    with db.session() as session:
        system_repo.set_config(
            session,
            "last_retention_run",
            (now_utc() - timedelta(days=40)).isoformat(),
            "上次数据清理时间（内部）",
        )
    assert await service.run_if_due() is not None


def test_months_ago_handles_month_end():
    moment = beijing(2026, 3, 31, 12, 0)
    assert months_ago(moment, 1) == beijing(2026, 2, 28, 12, 0)
    assert months_ago(beijing(2024, 3, 31, 12, 0), 1) == beijing(2024, 2, 29, 12, 0)


def test_recovery_requeues_running_summary_work(db):
    create_group(db)
    running_id = add_summary_task(
        db, "10001", beijing(2026, 10, 3, 10, 0), beijing(2026, 10, 3, 11, 0),
        status="running",
    )
    queued_id = add_summary_task(
        db, "10001", beijing(2026, 10, 3, 9, 0), beijing(2026, 10, 3, 10, 0),
        status="queued",
    )
    with db.session() as session:
        session.add(
            SummaryChunk(
                summary_task_id=running_id,
                chunk_index=1,
                message_count=10,
                status="running",
            )
        )
        session.add(
            SummaryChunk(
                summary_task_id=running_id,
                chunk_index=2,
                message_count=10,
                status="success",
                interim_summary="ok",
            )
        )

    counts = recover_on_startup(db)

    assert counts == {
        "summary_tasks": 1,
        "summary_chunks": 1,
        "qq_tasks": 0,
        "email_tasks": 0,
    }
    with db.session() as session:
        assert session.get(SummaryTask, running_id).status == "queued"
        assert session.get(SummaryTask, queued_id).status == "queued"
        chunks = list(
            session.scalars(
                select(SummaryChunk).order_by(SummaryChunk.chunk_index)
            )
        )
    assert [chunk.status for chunk in chunks] == ["pending", "success"]
    assert chunks[1].interim_summary == "ok"


def test_recovery_marks_in_flight_sends_uncertain(db):
    create_group(db)
    summary_id = add_summary(db, "10001", beijing(2026, 10, 3, 10, 0), beijing(2026, 10, 3, 11, 0))
    subscription_id = add_subscription(db, to=["owner@example.com"])
    with db.session() as session:
        qq = QQSendTask(
            summary_id=summary_id,
            recipient_qq="123456",
            status="sending",
            idempotency_key="qq-sending",
        )
        email_retry = EmailSendTask(
            subscription_id=subscription_id,
            period_start=beijing(2026, 10, 3, 10, 0),
            period_end=beijing(2026, 10, 3, 11, 0),
            subject="发送中",
            status="sending",
            retry_count=0,
            max_retries=3,
            idempotency_key="email-sending",
        )
        email_exhausted = EmailSendTask(
            subscription_id=subscription_id,
            period_start=beijing(2026, 10, 3, 9, 0),
            period_end=beijing(2026, 10, 3, 10, 0),
            subject="额度用尽",
            status="sending",
            retry_count=3,
            max_retries=3,
            idempotency_key="email-exhausted",
        )
        email_accepted = EmailSendTask(
            subscription_id=subscription_id,
            period_start=beijing(2026, 10, 3, 8, 0),
            period_end=beijing(2026, 10, 3, 9, 0),
            subject="已接受",
            status="graph_accepted",
            idempotency_key="email-accepted",
        )
        session.add_all([qq, email_retry, email_exhausted, email_accepted])
        session.flush()
        qq_id, retry_id, exhausted_id, accepted_id = (
            qq.id,
            email_retry.id,
            email_exhausted.id,
            email_accepted.id,
        )

    counts = recover_on_startup(db)

    assert counts["qq_tasks"] == 1
    assert counts["email_tasks"] == 2
    with db.session() as session:
        qq = session.get(QQSendTask, qq_id)
        retry = session.get(EmailSendTask, retry_id)
        exhausted = session.get(EmailSendTask, exhausted_id)
        accepted = session.get(EmailSendTask, accepted_id)
    assert qq.status == "failed"
    assert qq.last_error == UNCERTAIN_NOTE
    assert retry.status == "retrying"
    assert retry.retry_count == 1
    assert retry.failure_kind == "uncertain"
    assert retry.retry_after_at is not None
    assert exhausted.status == "failed"
    assert exhausted.failure_kind == "uncertain"
    assert accepted.status == "graph_accepted"


def test_recovery_respects_uncertain_retry_switch(db):
    subscription_id = add_subscription(db, to=["owner@example.com"])
    with db.session() as session:
        ConfigService(session).update({"email_retry_uncertain": False})
        task = EmailSendTask(
            subscription_id=subscription_id,
            period_start=beijing(2026, 10, 3, 10, 0),
            period_end=beijing(2026, 10, 3, 11, 0),
            subject="发送中",
            status="sending",
            retry_count=0,
            max_retries=3,
            idempotency_key="email-no-retry",
        )
        session.add(task)
        session.flush()
        task_id = task.id

    recover_on_startup(db)

    with db.session() as session:
        stored = session.get(EmailSendTask, task_id)
    assert stored.status == "failed"
    assert stored.failure_kind == "uncertain"
