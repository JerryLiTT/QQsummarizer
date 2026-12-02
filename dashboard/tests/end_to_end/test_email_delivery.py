"""End-to-end scenarios 4, 5, 9, 10, 11, 12, 13 and 14 from the spec.

Microsoft Graph and MSAL are replaced with ``httpx.MockTransport`` and a fake
silent-refresh application. A ``202`` from Graph is only ever treated as
"accepted", never as delivered.
"""

from __future__ import annotations

from datetime import timedelta

import httpx

from app.core.config import Settings
from app.core.exceptions import PermanentSendFailure
from app.core.timezone import now_utc
from app.database.models import EmailSendTask, Summary
from app.database.repositories import emails as email_repo
from app.senders.email.email_sender import EmailSendTaskService
from app.senders.email.graph_client import GraphClient
from app.senders.email.oauth_manager import OAuthManager
from app.summarization.summary_service import SummaryService
from tests.support import (
    FakeAI,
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


def _settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "storage",
        log_dir=tmp_path / "logs",
        microsoft_client_id="client-id",
    )


def _group_with_summary(
    db,
    group_id: str = "10001",
    name: str = "测试群",
    *,
    messages: int = 2,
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
        short=f"{name}的短总结。",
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


def _task(db, task_id: int) -> EmailSendTask:
    with db.session() as session:
        return session.get(EmailSendTask, task_id)


async def test_case4_empty_period_still_sends_a_no_message_email(db):
    create_group(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    graph = FakeGraph()
    service = EmailSendTaskService(db, FakeOAuth(), graph)

    outcome = service.enqueue_period(subscription_id, START, END)

    assert outcome.task is not None
    assert "0条消息" in outcome.task.subject
    assert "本周期没有消息。" in outcome.task.body_text
    assert await service.process_next() is True
    assert _task(db, outcome.task.id).status == "graph_accepted"
    assert len(graph.calls) == 1


async def test_case5_partial_groups_are_marked_in_the_email(db):
    _group_with_summary(db, "10001", "有消息的群", messages=3)
    create_group(db, "10002", "空群")
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001", "10002"], to=["owner@example.com"]
    )
    graph = FakeGraph()
    service = EmailSendTaskService(db, FakeOAuth(), graph)

    outcome = service.enqueue_period(subscription_id, START, END)

    assert outcome.task is not None
    assert outcome.digest.active_group_count == 1
    assert outcome.digest.total_messages == 3
    assert "【群聊：有消息的群】" in outcome.task.body_text
    assert "有消息的群的短总结。" in outcome.task.body_text
    assert "【群聊：空群】" in outcome.task.body_text
    assert "本周期无消息。" in outcome.task.body_text
    assert "1个有消息的群" in outcome.task.subject


async def test_case9_expired_access_token_is_refreshed_silently(db, tmp_path):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(202)

    graph = GraphClient(
        httpx.AsyncClient(
            base_url="https://graph.microsoft.com/v1.0",
            transport=httpx.MockTransport(handler),
        )
    )

    class SilentRefreshApp:
        """MSAL returns a fresh access token from the cached refresh token."""

        def get_accounts(self):
            return [{"username": "sender@example.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "fresh-token"}

    notifier = RecordingNotifier()
    oauth = OAuthManager(db, _settings(tmp_path), graph)
    oauth._app = lambda: SilentRefreshApp()  # type: ignore[method-assign]
    service = EmailSendTaskService(db, oauth, graph, notifier=notifier)
    task = service.enqueue_period(subscription_id, START, END).task
    assert task is not None

    assert await service.process_next() is True

    stored = _task(db, task.id)
    assert stored.status == "graph_accepted"
    assert len(captured) == 1
    assert captured[0].headers["authorization"] == "Bearer fresh-token"
    assert notifier.messages == []
    with db.session() as session:
        assert email_repo.get_account(session).oauth_status == "connected"
    await graph.close()


async def test_case10_reauthorization_pauses_then_resumes_the_backlog(db, tmp_path):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )

    class Holder:
        app: object

    class NoAccountsApp:
        def get_accounts(self):
            return []

    class ReauthorizedApp:
        def get_accounts(self):
            return [{"username": "sender@example.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "new-token"}

    holder = Holder()
    holder.app = NoAccountsApp()
    notifier = RecordingNotifier()
    graph = FakeGraph()
    oauth = OAuthManager(db, _settings(tmp_path), graph)
    oauth._app = lambda: holder.app  # type: ignore[method-assign]
    service = EmailSendTaskService(db, oauth, graph, notifier=notifier)
    task = service.enqueue_period(subscription_id, START, END).task
    assert task is not None

    assert await service.process_next() is True

    held = _task(db, task.id)
    assert held.status == "queued"
    assert held.failure_kind == "auth"
    assert len(notifier.messages) == 1
    assert "重新授权" in notifier.messages[0]
    with db.session() as session:
        assert email_repo.get_account(session).oauth_status == "needs_reauth"

    holder.app = ReauthorizedApp()
    assert await service.process_next() is True

    resumed = _task(db, task.id)
    assert resumed.status == "graph_accepted"
    assert len(graph.calls) == 1
    with db.session() as session:
        assert email_repo.get_account(session).oauth_status == "connected"


async def test_case11_graph_429_waits_for_retry_after(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(429, headers={"retry-after": "120"})

    graph = GraphClient(
        httpx.AsyncClient(
            base_url="https://graph.microsoft.com/v1.0",
            transport=httpx.MockTransport(handler),
        )
    )
    service = EmailSendTaskService(db, FakeOAuth(), graph)
    task = service.enqueue_period(subscription_id, START, END).task
    assert task is not None

    assert await service.process_next() is True

    stored = _task(db, task.id)
    assert stored.status == "retrying"
    assert stored.failure_kind == "transient"
    assert stored.retry_after_at is not None
    delta = stored.retry_after_at - now_utc()
    assert timedelta(seconds=100) <= delta <= timedelta(seconds=130)

    # A second tick before Retry-After must not call Graph again.
    assert await service.process_next() is False
    assert len(captured) == 1
    await graph.close()


async def test_case12_email_failure_does_not_rerun_ai(db):
    create_group(db)
    add_message(db, "10001", "m1", "消息", beijing(2026, 10, 3, 10, 5))
    ai = FakeAI()
    summaries = SummaryService(db, ai)
    add_summary_task(db, "10001", START, END)
    summary = await summaries.process_next()
    assert summary is not None
    assert len(ai.prompts) == 1

    add_email_account(db)
    subscription_id = add_subscription(
        db, group_ids=["10001"], to=["owner@example.com"]
    )
    service = EmailSendTaskService(
        db,
        FakeOAuth(),
        FakeGraph(errors=[PermanentSendFailure("收件人被拒绝")]),
        notifier=RecordingNotifier(),
    )
    task = service.enqueue_period(subscription_id, START, END).task
    assert task is not None

    assert await service.process_next() is True

    assert _task(db, task.id).status == "failed"
    assert len(ai.prompts) == 1  # the saved summary was reused, AI did not run
    with db.session() as session:
        assert len(list(session.query(Summary))) == 1

    assert service.retry_task(task.id).status == "queued"
    assert len(ai.prompts) == 1


async def test_case13_two_subscriptions_to_the_same_mailbox_are_not_merged(db):
    _group_with_summary(db)
    add_email_account(db)
    first = add_subscription(
        db, name="订阅一", group_ids=["10001"], to=["owner@example.com"]
    )
    second = add_subscription(
        db, name="订阅二", group_ids=["10001"], to=["owner@example.com"]
    )
    graph = FakeGraph()
    service = EmailSendTaskService(db, FakeOAuth(), graph)

    task_a = service.enqueue_period(first, START, END).task
    task_b = service.enqueue_period(second, START, END).task
    assert task_a is not None and task_b is not None
    assert task_a.id != task_b.id

    assert await service.process_next() is True
    assert await service.process_next() is True

    assert len(graph.calls) == 2  # two separate emails, no automatic merge
    assert [call["to"] for call in graph.calls] == [
        ["owner@example.com"],
        ["owner@example.com"],
    ]
    assert _task(db, task_a.id).status == "graph_accepted"
    assert _task(db, task_b.id).status == "graph_accepted"


async def test_case14_to_cc_bcc_duplicates_are_removed(db):
    _group_with_summary(db)
    add_email_account(db)
    subscription_id = add_subscription(
        db,
        group_ids=["10001"],
        to=["Owner@Example.com"],
        cc=["OWNER@example.com", "cc@Example.com"],
        bcc=["owner@example.com", "bcc@example.com"],
    )
    graph = FakeGraph()
    service = EmailSendTaskService(db, FakeOAuth(), graph)

    outcome = service.enqueue_period(subscription_id, START, END)

    assert outcome.task is not None
    assert outcome.digest.recipients == {
        "to": ["owner@example.com"],
        "cc": ["cc@example.com"],
        "bcc": ["bcc@example.com"],
    }
    assert await service.process_next() is True
    call = graph.calls[0]
    assert call["to"] == ["owner@example.com"]
    assert call["cc"] == ["cc@example.com"]
    assert call["bcc"] == ["bcc@example.com"]
