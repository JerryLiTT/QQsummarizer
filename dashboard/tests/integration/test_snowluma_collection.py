from __future__ import annotations

import asyncio
import json
from datetime import timedelta, timezone
from http import HTTPStatus
from types import SimpleNamespace

import httpx
import pytest
import websockets
from sqlalchemy import select

from app.core.timezone import now_utc
from app.database.models import Group, MediaFile, Message, RecallEvent, SummaryTask
from app.media.downloader import MediaDownloader
from app.messages.backfill import MessageBackfill
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatClient
from app.napcat.connection_manager import ConnectionManager
from app.scheduler.scheduler import Scheduler
from tests.support import add_media, add_summary_task, create_group


def _onebot(handler, monkeypatch):
    async def handle_request(self, request):
        assert request.headers["authorization"] == "Bearer test-http-token"
        if request.url.path == "/get_status":
            return _ok({"online": True})
        return handler(request.url.path, json.loads(request.content))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_request)
    return NapCatClient("http://127.0.0.1:3000", "test-http-token", snowluma=True)


def _ok(data):
    return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})


def _history_row(message_id, when, *, user_id=20001, text="测试"):
    return {
        "message_id": message_id,
        "time": int(when.replace(tzinfo=timezone.utc).timestamp()),
        "user_id": user_id,
        "sender": {"nickname": "测试用户"},
        "message": text,
    }


def _live_event(message_id, when):
    return {
        **_history_row(message_id, when),
        "post_type": "message",
        "message_type": "group",
        "group_id": 10001,
        "self_id": 99999,
    }


async def test_snowluma_backfill_follows_message_ids_and_normalizes_cq(db, monkeypatch):
    create_group(db)
    live_at = (now_utc() - timedelta(minutes=10)).replace(microsecond=0)
    create_group(db, "10002", created_at=live_at)
    before = _history_row(91, live_at - timedelta(seconds=1), text="旧消息")
    pivot = _history_row(-92, live_at + timedelta(seconds=1))
    own = _history_row(
        93,
        live_at + timedelta(seconds=2),
        user_id=99999,
        text="A&#91;x&#93;[CQ:reply,id=-92][CQ:image,file=photo.jpg,url=https://gchat.qpic.cn/a]",
    )
    old_live = _history_row(92, live_at)
    anchors = []

    def handler(path, body):
        if path == "/get_login_info":
            return _ok({"user_id": 99999})
        assert path == "/get_group_msg_history"
        if body["group_id"] == 10002:
            return _ok({"messages": []})
        assert body["group_id"] == 10001
        assert "message_seq" not in body and "reverse_order" not in body
        anchors.append(body.get("message_id"))
        if body.get("message_id") == -92:
            return _ok({"messages": [before, old_live, pivot]})
        return _ok({"messages": [pivot, own]})

    client = _onebot(handler, monkeypatch)
    try:
        collector = MessageCollector(db, client)
        await collector.handle_event(_live_event(92, live_at))
        task_id = add_summary_task(
            db, "10001", live_at, live_at + timedelta(minutes=5), status="empty"
        )
        stats = await MessageBackfill(db, client, collector, serve_summaries=False).run_once(
            lookback_hours=72
        )
    finally:
        await client.close()

    assert anchors == [None, -92]
    assert (stats.groups, stats.stored, stats.errors) == (2, 2, 0)
    with db.session() as session:
        rows = list(session.scalars(select(Message).order_by(Message.message_time)))
        assert [row.message_id for row in rows] == ["92", "-92", "93"]
        assert rows[-1].text_content == "A[x][图片]"
        assert rows[-1].reply_to_message_id == "-92"
        assert rows[-1].is_self_message is True
        media = session.scalar(select(MediaFile))
        assert (media.message_id, media.original_filename) == ("93", "photo.jpg")
        assert session.get(SummaryTask, task_id).status == "empty"


@pytest.mark.parametrize("failed_page", [False, True])
async def test_snowluma_history_pauses_at_incomplete_checkpoint(db, monkeypatch, failed_page):
    create_group(db)
    live_at = (now_utc() - timedelta(minutes=10)).replace(microsecond=0)
    after = _history_row(93, live_at + timedelta(minutes=1))

    def handler(path, body):
        if path == "/get_login_info":
            return _ok({"user_id": 99999})
        assert path == "/get_group_msg_history"
        if failed_page and body.get("message_id") == 93:
            return httpx.Response(503, json={"status": "failed", "retcode": 103})
        return _ok({"messages": [after]})

    client = _onebot(handler, monkeypatch)
    try:
        collector = MessageCollector(db, client)
        await collector.handle_event(_live_event(92, live_at))
        stats = await MessageBackfill(db, client, collector, serve_summaries=False).run_once(
            lookback_hours=72
        )
    finally:
        await client.close()

    assert (stats.stored, stats.errors) == (1, 1)
    with db.session() as session:
        group = session.scalar(select(Group))
        assert group.backfill_cursor_at is None


async def test_explicit_snowluma_backfill_includes_quiet_groups_and_older_messages(db, monkeypatch):
    create_group(db)
    create_group(db, "10002")
    create_group(db, "10003", enabled=False)
    start = (now_utc() - timedelta(hours=2)).replace(microsecond=0)
    live_at = start + timedelta(hours=1)
    visited = []

    def handler(path, body):
        if path == "/get_login_info":
            return _ok({"user_id": 99999})
        assert path == "/get_group_msg_history"
        group_id = body["group_id"]
        visited.append(group_id)
        history = [_history_row(90, start - timedelta(seconds=1)), _history_row(91, start)]
        if group_id == 10001:
            history.append(_history_row(92, live_at))
        return _ok({"messages": history})

    client = _onebot(handler, monkeypatch)
    try:
        collector = MessageCollector(db, client)
        await collector.handle_event(_live_event(92, live_at))
        older_checkpoint = start - timedelta(days=1)
        with db.session() as session:
            group = session.scalar(select(Group).where(Group.group_id == "10001"))
            group.backfill_cursor_at = older_checkpoint
        backfill = MessageBackfill(db, client, collector, serve_summaries=False)
        first = await backfill.run_once(lookback_hours=24, from_time=start)
        second = await backfill.run_once(lookback_hours=24, from_time=start)
    finally:
        await client.close()
    assert (first.groups, first.stored, first.errors) == (2, 2, 0)
    assert (second.groups, second.stored, second.errors) == (2, 0, 0)
    assert sorted(visited) == [10001, 10001, 10002, 10002]
    with db.session() as session:
        group = session.scalar(select(Group).where(Group.group_id == "10001"))
        assert group.backfill_cursor_at == older_checkpoint
        rows = session.execute(select(Message.group_id, Message.message_id)).all()
        assert sorted(rows) == [("10001", "91"), ("10001", "92"), ("10002", "91")]


async def test_snowluma_recall_uses_cq_body_for_late_original(db, monkeypatch):
    create_group(db)
    now = now_utc()
    original = _history_row(92, now - timedelta(seconds=5), text="撤回[CQ:image,file=photo.jpg]")

    def handler(path, body):
        assert path == "/get_msg" and body == {"message_id": 92}
        return _ok(original)

    client = _onebot(handler, monkeypatch)
    try:
        collector = MessageCollector(db, client)
        await collector.handle_event({
            "post_type": "notice",
            "notice_type": "group_recall",
            "group_id": 10001,
            "message_id": 92,
            "time": int(now.replace(tzinfo=timezone.utc).timestamp()),
            "user_id": 20001,
        })
        await collector.handle_event(_live_event(92, now - timedelta(seconds=5)))
    finally:
        await client.close()

    with db.session() as session:
        recall = session.scalar(select(RecallEvent))
        assert recall.original_message_content == "撤回[图片]"
        assert session.scalar(select(Message)).is_recalled is True


async def test_snowluma_media_only_downloads_approved_https_qq_content(db, media_root):
    create_group(db)

    def add_pending(message_id, url):
        return add_media(
            db, "10001", message_id, "image", now_utc(), filename="photo.jpg",
            status="pending", source_reference=json.dumps({"url": url}),
        )

    allowed = add_pending("1", "https://gchat.qpic.cn/ok")
    redirected = add_pending("2", "https://gchat.qpic.cn/redirect")
    external = add_pending("3", "https://gchat.qpic.cn.example.org/blocked")
    cdn_redirect = add_pending("4", "https://gchat.qpic.cn/cdn-redirect")
    requested = []

    def handle_content(request):
        requested.append(str(request.url))
        assert "authorization" not in request.headers
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:3000/blocked"})
        if request.url.path == "/cdn-redirect":
            return httpx.Response(302, headers={"Location": "https://multimedia.nt.qq.com.cn/ok"})
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"fixture")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle_content), follow_redirects=True)
    client = NapCatClient("http://127.0.0.1:3000", "test-http-token", snowluma=True)
    downloader = MediaDownloader(db, media_root, client, http_client=http)
    try:
        assert await downloader.download_one(allowed) is True
        assert await downloader.download_one(redirected) is False
        assert await downloader.download_one(external) is False
        assert await downloader.download_one(cdn_redirect) is True
    finally:
        await downloader.close()
        await client.close()

    assert requested == [
        "https://gchat.qpic.cn/ok",
        "https://gchat.qpic.cn/redirect",
        "https://gchat.qpic.cn/cdn-redirect",
        "https://multimedia.nt.qq.com.cn/ok",
    ]
    with db.session() as session:
        assert session.get(MediaFile, allowed).download_status == "downloaded"
        assert session.get(MediaFile, redirected).download_status != "downloaded"
        assert session.get(MediaFile, external).download_status != "downloaded"


async def test_snowluma_group_files_resolve_only_opaque_references(db, media_root, monkeypatch):
    create_group(db)
    file_id = "/01234567-0123-0123-0123-0123456789ab"
    calls = []

    def handler(path, body):
        assert path == "/get_group_file_url"
        calls.append(body)
        return _ok({"url": "https://grouptalk.c2c.qq.com/file"})

    def add_pending(message_id, reference):
        return add_media(
            db, "10001", message_id, "file", now_utc(), filename="file.txt",
            status="pending", source_reference=json.dumps(reference),
        )

    valid = add_pending("1", {"file_id": file_id, "busid": "102"})
    invalid = add_pending("2", {"file_id": "../test/path.txt"})
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, content=b"fixture"
    )))
    client = _onebot(handler, monkeypatch)
    downloader = MediaDownloader(db, media_root, client, http_client=http)
    try:
        assert await downloader.download_one(valid) is True
        assert await downloader.download_one(invalid) is False
    finally:
        await downloader.close()
        await client.close()

    assert calls == [{"group_id": 10001, "file_id": file_id, "busid": 102}]


async def test_snowluma_sends_private_messages_as_plain_text(monkeypatch):
    def handler(path, body):
        assert path == "/send_private_msg"
        assert body == {"user_id": 10001, "message": "text [CQ:face,id=1]", "auto_escape": True}
        return _ok({"message_id": 87})

    client = _onebot(handler, monkeypatch)
    try:
        assert await client.send_private_msg("10001", "text [CQ:face,id=1]") == "87"
    finally:
        await client.close()


async def test_snowluma_websocket_uses_its_own_token_and_login_identity(db, monkeypatch):
    create_group(db)
    client = _onebot(lambda path, body: _ok({"user_id": 99999}), monkeypatch)
    collected = asyncio.Event()
    collector = MessageCollector(db, client)

    async def on_event(payload):
        await collector.handle_event(payload)
        collected.set()

    def authorize(connection, request):
        if request.headers.get("Authorization") != "Bearer test-ws-token":
            return connection.respond(HTTPStatus.UNAUTHORIZED, "unauthorized")
        return None

    async def server(websocket):
        event = _live_event(92, now_utc())
        event.pop("self_id")
        event["user_id"] = 99999
        await websocket.send(json.dumps(event))
        await websocket.wait_closed()

    try:
        async with websockets.serve(server, "127.0.0.1", 0, process_request=authorize) as fixture:
            port = fixture.sockets[0].getsockname()[1]
            connection = ConnectionManager(
                f"ws://127.0.0.1:{port}", client, on_event, access_token="test-ws-token"
            )
            connection.start()
            try:
                await asyncio.wait_for(collected.wait(), timeout=3)
            finally:
                await connection.stop()
    finally:
        await client.close()

    with db.session() as session:
        assert session.scalar(select(Message)).is_self_message is True


async def test_snowluma_websocket_rejects_redirect_to_another_origin(monkeypatch):
    client = _onebot(lambda path, body: _ok({"user_id": 99999}), monkeypatch)
    redirected_headers = []

    async def server(websocket):
        await websocket.wait_closed()

    async def on_event(payload):
        pass

    def trap(connection, request):
        redirected_headers.append(request.headers.get("Authorization"))
        return connection.respond(HTTPStatus.FORBIDDEN, "forbidden")

    try:
        async with websockets.serve(server, "127.0.0.1", 0, process_request=trap) as target:
            target_port = target.sockets[0].getsockname()[1]

            def redirect(connection, request):
                response = connection.respond(HTTPStatus.FOUND, "redirecting")
                response.headers["Location"] = f"ws://127.0.0.1:{target_port}"
                return response

            async with websockets.serve(
                server, "127.0.0.1", 0, process_request=redirect
            ) as fixture:
                port = fixture.sockets[0].getsockname()[1]
                connection = ConnectionManager(
                    f"ws://127.0.0.1:{port}", client, on_event, access_token="test-ws-token"
                )
                connection.start()
                try:
                    async with asyncio.timeout(3):
                        while not connection.status.reconnect_count:
                            await asyncio.sleep(0.01)
                finally:
                    await connection.stop()
    finally:
        await client.close()

    assert redirected_headers == []


async def test_cloud_scheduler_keeps_delivery_and_maintenance_without_native_summaries(db):
    now = now_utc()
    create_group(db, created_at=now - timedelta(hours=3))
    native_task = add_summary_task(
        db, "10001", now - timedelta(hours=2), now - timedelta(hours=1), is_auto=False
    )
    calls = []

    async def record(name):
        calls.append(name)

    scheduler = Scheduler(
        db,
        providers=SimpleNamespace(paused=False, browser_available=True),
        summaries=SimpleNamespace(process_next=lambda: record("summary")),
        qq=SimpleNamespace(process_next=lambda: record("qq")),
        email=SimpleNamespace(
            enqueue_due=lambda: calls.append("email-enqueue"),
            process_next=lambda: record("email"),
        ),
        media=SimpleNamespace(process_pending=lambda size: record("media")),
        quota=SimpleNamespace(enforce=lambda: calls.append("quota")),
        retention=SimpleNamespace(run_if_due=lambda: record("retention")),
        serve_summaries=False,
    )
    scheduler.QUOTA_INTERVAL = 0
    scheduler.RETENTION_INTERVAL = 0
    await scheduler._queue_worker()
    await scheduler._summary_worker()
    await scheduler._delivery_worker()

    assert calls == ["email-enqueue", "quota", "retention", "qq", "email", "media"]
    with db.session() as session:
        assert [(task.id, task.status) for task in session.scalars(select(SummaryTask))] == [
            (native_task, "queued")
        ]
