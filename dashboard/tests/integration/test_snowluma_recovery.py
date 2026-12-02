from datetime import timedelta, timezone

from sqlalchemy import select

from app.core.timezone import now_utc
from app.database.models import Group, Message
from app.messages.backfill import MessageBackfill
from app.messages.collector import MessageCollector
from tests.support import create_group


def message(message_id, when):
    return {
        "post_type": "message", "message_type": "group", "group_id": 10001,
        "self_id": 99999, "user_id": 20001, "message_id": message_id,
        "time": int(when.replace(tzinfo=timezone.utc).timestamp()), "message": "补采测试",
    }


class HistoryFixture:
    snowluma = True
    online = True

    def __init__(self, pages):
        self.pages = pages
        self.requests = []

    async def get_status(self):
        return {"online": self.online}

    async def get_login_info(self):
        return {"user_id": 99999}

    async def get_group_msg_history(self, group_id, *, message_id, count):
        assert group_id == "10001"
        self.requests.append(message_id)
        return self.pages.get(message_id, [])


async def test_recovery_uses_established_checkpoint_after_long_shutdown(db):
    now = now_utc().replace(microsecond=0)
    start = now - timedelta(days=5)
    create_group(db, created_at=start - timedelta(hours=1))
    with db.session() as session:
        group = session.scalar(select(Group))
        group.backfill_cursor_at = start
    client = HistoryFixture({
        None: [message(1, start - timedelta(seconds=1)), message(2, start + timedelta(hours=12))],
    })
    recovery = MessageBackfill(db, client, MessageCollector(db, client), serve_summaries=False)
    result = await recovery.run_once(lookback_hours=72)
    assert result.stored == 1
    with db.session() as session:
        assert session.scalar(select(Message.message_id)) == "2"
        assert session.scalar(select(Group.backfill_cursor_at)) > start
    assert recovery.tasks()[0]["state"] == "complete"


async def test_quiet_group_recovers_from_saved_page_after_process_restart(db, monkeypatch):
    monkeypatch.setattr("app.messages.snowluma_recovery.PAGES_PER_PASS", 1)
    now = now_utc().replace(microsecond=0)
    monkeypatch.setattr("app.messages.snowluma_recovery.now_utc", lambda: now)
    start = now - timedelta(minutes=20)
    create_group(db, created_at=start)
    client = HistoryFixture({
        None: [message(3, start + timedelta(minutes=8))],
        3: [message(1, start - timedelta(seconds=1)), message(2, start + timedelta(minutes=2))],
    })
    first_process = MessageBackfill(db, client, MessageCollector(db, client), serve_summaries=False)
    first = await first_process.run_once(lookback_hours=72)
    assert (first.stored, first.pending) == (1, 1)
    with db.session() as session:
        assert session.scalar(select(Group.backfill_cursor_at)) is None

    restarted = MessageBackfill(db, client, MessageCollector(db, client), serve_summaries=False)
    assert restarted.tasks()[0]["state"] == "pending"
    assert "anchor" not in restarted.tasks()[0]
    client.online = False
    assert (await restarted.run_once(lookback_hours=72)).waiting
    assert client.requests == [None]
    client.online = True
    continued = await restarted.run_once(lookback_hours=72)
    assert (continued.stored, continued.pending, continued.errors) == (1, 0, 0)
    assert client.requests == [None, 3]
    assert restarted.tasks()[0]["stored"] == 2
    assert (await restarted.run_once(lookback_hours=72, continuation_only=True)).stored == 0
    assert client.requests == [None, 3]
    with db.session() as session:
        assert set(session.scalars(select(Message.message_id))) == {"2", "3"}
        assert session.scalar(select(Group.backfill_cursor_at)) == now


async def test_repeated_history_page_is_kept_as_retry_and_catches_newer_gap(db, monkeypatch):
    moment = [now_utc().replace(microsecond=0)]
    monkeypatch.setattr("app.messages.snowluma_recovery.now_utc", lambda: moment[0])
    start = moment[0] - timedelta(minutes=20)
    create_group(db, created_at=start - timedelta(days=1))
    with db.session() as session:
        session.scalar(select(Group)).backfill_cursor_at = start
    last_page = [message(4, start + timedelta(minutes=1))]
    client = HistoryFixture({None: last_page, 4: last_page})
    runner = MessageBackfill(db, client, MessageCollector(db, client), serve_summaries=False)
    result = await runner.run_once(lookback_hours=72)
    task = runner.tasks()[0]
    assert (result.stored, result.errors, task["state"], task["retries"]) == (1, 1, "retry", 1)
    with db.session() as session:
        assert session.scalar(select(Group.backfill_cursor_at)) == start

    assert (await runner.run_once(lookback_hours=72)).errors == 1
    assert client.requests == [None, 4]
    after_previous_attempt = moment[0] + timedelta(seconds=20)
    moment[0] += timedelta(seconds=31)
    client.pages[None] = [
        message(1, start - timedelta(seconds=1)),
        *last_page,
        message(5, after_previous_attempt),
    ]
    assert (await runner.run_once(lookback_hours=72)).stored == 1
    assert runner.tasks()[0]["state"] == "complete"
    with db.session() as session:
        assert set(session.scalars(select(Message.message_id))) == {"4", "5"}
        assert session.scalar(select(Group.backfill_cursor_at)) == moment[0]


async def test_first_history_for_previously_empty_group_can_finish(db, monkeypatch):
    clock = [now_utc().replace(microsecond=0)]
    monkeypatch.setattr("app.messages.snowluma_recovery.now_utc", lambda: clock[0])
    create_group(db, created_at=clock[0] - timedelta(minutes=9))
    client = HistoryFixture({})
    runner = MessageBackfill(db, client, MessageCollector(db, client), serve_summaries=False)
    assert (await runner.run_once(lookback_hours=72)).errors == 0
    first_message_at = clock[0] + timedelta(minutes=3)
    clock[0] += timedelta(minutes=10)
    client.pages[None] = [message(4, first_message_at)]
    result = await runner.run_once(lookback_hours=72)
    assert (result.stored, result.errors, runner.tasks()[0]["state"]) == (1, 0, "complete")
