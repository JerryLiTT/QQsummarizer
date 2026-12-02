from datetime import datetime, timedelta

from app.services.dashboard_service import dashboard_snapshot
from tests.support import add_message, create_group


def test_dashboard_message_windows_follow_beijing_send_time(db, monkeypatch):
    now = datetime(2026, 12, 1, 11, 30)
    midnight_utc = datetime(2026, 11, 30, 16)
    monkeypatch.setattr("app.services.dashboard_service.now_utc", lambda: now)
    group_id = create_group(db)
    for message_id, when in (
        ("1", midnight_utc - timedelta(seconds=1)),
        ("2", midnight_utc),
        ("3", now - timedelta(hours=1, seconds=1)),
        ("4", now - timedelta(hours=1)),
        ("5", now),
        ("6", now + timedelta(seconds=1)),
    ):
        add_message(db, group_id, message_id, "计数样例", when)
    assert dashboard_snapshot(db)["messages"] == {"total": 6, "today": 4, "last_hour": 2}
