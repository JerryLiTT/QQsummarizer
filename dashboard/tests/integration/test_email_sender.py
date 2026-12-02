from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.exceptions import (
    AuthExpired,
    ConfigurationError,
    PermanentSendFailure,
    SendFailed,
    UncertainDelivery,
    ValidationError,
)
from app.core.timezone import now_utc, period_for
from app.database.models import EmailSendTask
from app.database.repositories import emails as email_repo
from app.senders.email.email_sender import EmailSendTaskService
from app.services.config_service import ConfigService
from tests.support import (
    FakeGraph,
    FakeOAuth,
    RecordingNotifier,
    add_email_account,
    add_message,
    add_subscription,
    add_summary,
    add_summary_task,
    beijing,
    create_group,
)

START = beijing(2026, 10, 3, 10, 0)
END = beijing(2026, 10, 3, 11, 0)


def _group_with_summary(
    db,
    group_id: str = "10001",
    name: str = "测试群",
    *,
    messages: int = 2,
    short: str = "本周期讨论了项目进度。",
) -> None:
    create_group(db, group_id=group_id, name=name)
    for index in range(messages):
        add_message(
            db,
            group_id,
            f"{group_id}-m{index}",
            f"消息 {index}",
            beijing(2026, 10, 3, 10, 5 + index),
        )
    add_summary(
        db,
        group_id,
        START,
        END,
        short=short,
        long="长总结内容。",
        focus=[
            {
                "category": "项目",
                "title": "联调",
                "content": "完成接口联调",
                "importance": "high",
            }
        ],
        source_message_count=messages,
    )


def _service(db, *, oauth=None, graph=None, notifier=None) -> EmailSendTaskService:
    return EmailSendTaskService(
        db,
        oauth or FakeOAuth(),
        graph or FakeGraph(),
        notifier=notifier,
    )


def _set(db, values: dict) -> None:
    with db.session() as session:
        ConfigService(session).update(values)


def _task(db, task_id: int) -> EmailSendTask:
    with db.session() as session:
        return session.get(EmailSendTask, task_id)


def test_auto_enqueue_is_one_task_per_period_and_manual_is_separate(db):
    _group_with_summary(db, "10001", "一班", messages=2)
    _group_with_summary(db, "10002", "二班", messages=3)
    add_email_account(db)
    subscription_id = add_subscription(
        db,
        group_ids=["10001", "10002"],
        to=["Owner@Example.com"],
        cc=["cc@example.com"],
        bcc=["owner@example.com"],
    )
    service = _service(db)

    outcome = service.enqueue_period(subscription_id, START, END)
    assert outcome.created is True
    assert outcome.task is not None
    assert outcome.digest.active_group_count == 2
    assert outcome.digest.total_messages == 5
    task = outcome.task
    assert task.status == "queued"
    assert "5条消息" in task.subject
    assert "2个有消息的群" in task.subject
    assert "一班" in task.body_text and "二班" in task.body_text
    assert "本周期讨论了项目进度。" in task.body_html

    again = service.enqueue_period(subscription_id, START, END)
    assert again.created is False
    assert again.task is not None and again.task.id == task.id

    manual = service.enqueue_period(subscription_id, START, END, is_manual=True)
    assert manual.created is True
    assert manual.task is not None and manual.task.id != task.id
    assert manual.task.is_manual is True


def test_enqueue_requires_to_recipient_and_respects_switches(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=[], cc=["cc@example.com"]
    )
    service = _service(db)
    with pytest.raises(ValidationError):
        service.enqueue_period(subscription_id, START, END)

    _set(db, {"email_global_enabled": False})
    with pytest.raises(ConfigurationError):
        service.enqueue_period(subscription_id, START, END)


def test_disabled_subscription_can_only_be_sent_manually(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"], enabled=False
    )
    service = _service(db)
    with pytest.raises(ValidationError):
        service.enqueue_period(subscription_id, START, END)
    manual = service.enqueue_period(subscription_id, START, END, is_manual=True)
    assert manual.task is not None


def test_pending_summary_is_not_faked_in_email(db):
    now = now_utc()
    current = period_for(now, 60)
    start, end = current.start, current.end
    create_group(db)
    add_message(db, "10001", "m1", "消息", start + timedelta(minutes=1))
    add_summary_task(db, "10001", start, end, status="running")
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    service = _service(db)

    blocked = service.enqueue_period(subscription_id, start, end)
    assert blocked.task is None
    assert blocked.digest.ready is False
    assert blocked.digest.pending_groups == ["测试群"]

    manual = service.enqueue_period(
        subscription_id, start, end, is_manual=True, allow_pending=True
    )
    assert manual.task is not None
    assert "总结正在进行中" in manual.task.body_text
    assert "【短总结】" not in manual.task.body_text
    assert "本周期讨论了" not in manual.task.body_text


async def test_send_success_is_graph_accepted_not_delivered(db):
    _group_with_summary(db)
    add_email_account(db, reply_to="reply@example.com")
    subscription_id = add_subscription(
        db,
        group_ids=["10001"],
        to=["owner@example.com"],
        cc=["cc@example.com"],
        bcc=["bcc@example.com"],
    )
    graph = FakeGraph()
    service = _service(db, graph=graph)
    task = service.enqueue_period(subscription_id, START, END).task
    assert task is not None

    assert await service.process_next() is True

    stored = _task(db, task.id)
    assert stored.status == "graph_accepted"
    assert stored.graph_accepted_at is not None
    assert stored.last_error == ""
    assert len(graph.calls) == 1
    call = graph.calls[0]
    assert call["token"] == "access-token"
    assert call["to"] == ["owner@example.com"]
    assert call["cc"] == ["cc@example.com"]
    assert call["bcc"] == ["bcc@example.com"]
    assert call["reply_to"] == "reply@example.com"
    assert stored.subject in call["subject"] or call["subject"] == stored.subject
    assert "短总结" in call["body_html"]


async def test_send_uses_current_recipients(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["old@example.com"]
    )
    graph = FakeGraph()
    service = _service(db, graph=graph)
    service.enqueue_period(subscription_id, START, END)

    with db.session() as session:
        email_repo.set_addresses(
            session,
            subscription_id,
            [{"address_type": "to", "email_address": "new@example.com"}],
        )

    await service.process_next()
    assert graph.calls[0]["to"] == ["new@example.com"]


async def test_graph_401_pauses_email_and_notifies_once(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    oauth = FakeOAuth()
    graph = FakeGraph(errors=[AuthExpired("授权失效")])
    notifier = RecordingNotifier()
    service = _service(db, oauth=oauth, graph=graph, notifier=notifier)
    task = service.enqueue_period(subscription_id, START, END).task

    assert await service.process_next() is True

    stored = _task(db, task.id)
    assert stored.status == "queued"
    assert stored.failure_kind == "auth"
    assert stored.last_error == "授权失效"
    assert oauth.reauth_errors == ["授权失效"]
    assert len(notifier.messages) == 1
    assert "重新授权" in notifier.messages[0]

    await service.process_next()
    assert len(notifier.messages) == 1


async def test_oauth_configuration_error_holds_task_without_notifying(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    oauth = FakeOAuth(error=ConfigurationError("OAuth 未配置"))
    notifier = RecordingNotifier()
    service = _service(db, oauth=oauth, notifier=notifier)
    task = service.enqueue_period(subscription_id, START, END).task

    await service.process_next()

    stored = _task(db, task.id)
    assert stored.status == "queued"
    assert stored.failure_kind == "configuration"
    assert notifier.messages == []


async def test_graph_429_retries_with_retry_after(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    service = _service(db, graph=FakeGraph(errors=[SendFailed("限流", retry_after=120)]))
    task = service.enqueue_period(subscription_id, START, END).task

    await service.process_next()

    stored = _task(db, task.id)
    assert stored.status == "retrying"
    assert stored.retry_count == 1
    assert stored.failure_kind == "transient"
    assert stored.retry_after_at is not None
    delta = stored.retry_after_at - now_utc()
    assert timedelta(seconds=100) <= delta <= timedelta(seconds=130)


async def test_permanent_failure_marks_failed_and_notifies(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    notifier = RecordingNotifier()
    service = _service(
        db,
        graph=FakeGraph(errors=[PermanentSendFailure("收件人不存在")]),
        notifier=notifier,
    )
    task = service.enqueue_period(subscription_id, START, END).task

    await service.process_next()

    stored = _task(db, task.id)
    assert stored.status == "failed"
    assert stored.failure_kind == "permanent"
    assert "收件人不存在" in stored.last_error
    assert len(notifier.messages) == 1
    assert "邮件发送失败" in notifier.messages[0]


async def test_uncertain_delivery_obeys_retry_switch(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    service = _service(
        db, graph=FakeGraph(errors=[UncertainDelivery("连接中断")])
    )
    task = service.enqueue_period(subscription_id, START, END).task
    await service.process_next()
    stored = _task(db, task.id)
    assert stored.status == "retrying"
    assert stored.failure_kind == "uncertain"
    assert "可能产生重复邮件" in stored.last_error

    _set(db, {"email_retry_uncertain": False})
    subscription_b = add_subscription(
        db, group_ids=["10001"], to=["other@example.com"], name="第二订阅"
    )
    graph = FakeGraph(errors=[UncertainDelivery("连接中断")])
    service = _service(db, graph=graph)
    task_b = service.enqueue_period(subscription_b, START, END).task
    notifier = RecordingNotifier()
    service.set_notifier(notifier)
    await service.process_next()
    stored_b = _task(db, task_b.id)
    assert stored_b.status == "failed"
    assert stored_b.failure_kind == "uncertain"
    assert "重复邮件风险" in stored_b.last_error
    assert len(notifier.messages) == 1


async def test_retry_and_cancel_guards(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    service = _service(db, graph=FakeGraph(errors=[PermanentSendFailure("拒绝")]))
    task = service.enqueue_period(subscription_id, START, END).task
    await service.process_next()

    retried = service.retry_task(task.id)
    assert retried.status == "queued"
    assert retried.retry_count == 0

    with db.session() as session:
        session.get(EmailSendTask, task.id).status = "graph_accepted"
    with pytest.raises(ValidationError):
        service.retry_task(task.id)
    with pytest.raises(ValidationError):
        service.cancel_task(task.id)

    with db.session() as session:
        row = session.get(EmailSendTask, task.id)
        row.status = "failed"
    cancelled = service.cancel_task(task.id)
    assert cancelled.status == "failed"
    assert cancelled.failure_kind == "cancelled"


def test_enqueue_due_creates_period_task_once(db):
    add_email_account(db)
    create_group(db)
    summary_period = (
        period_for(beijing(2026, 10, 3, 12, 30), 60).start
        - timedelta(minutes=60)
    )
    period_end = summary_period + timedelta(minutes=60)
    add_message(db, "10001", "old-m", "消息", summary_period + timedelta(minutes=5))
    add_summary(db, "10001", summary_period, period_end)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    service = _service(db)
    now = beijing(2026, 10, 3, 12, 30)

    assert service.enqueue_due(now=now) == 1
    with db.session() as session:
        tasks = email_repo.list_email_tasks(session, subscription_id=subscription_id)[0]
    assert len(tasks) == 1
    assert tasks[0].period_start == summary_period

    assert service.enqueue_due(now=now) == 0
    with db.session() as session:
        tasks = email_repo.list_email_tasks(session, subscription_id=subscription_id)[0]
    assert len(tasks) == 1


@pytest.mark.asyncio
async def test_global_switch_pauses_queued_email(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    graph = FakeGraph()
    service = _service(db, graph=graph)
    outcome = service.enqueue_period(subscription_id, START, END)
    assert outcome.task is not None

    _set(db, {"email_global_enabled": False})
    assert await service.process_next() is False
    assert graph.calls == []
    assert _task(db, outcome.task.id).status == "queued"
