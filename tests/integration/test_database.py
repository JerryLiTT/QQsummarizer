from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.database.models import Group
from tests.support import create_group


def test_session_commits_on_success(db):
    create_group(db, "10001", "提交测试")
    with db.session() as session:
        assert session.query(Group).count() == 1
    with db.session() as session:
        assert session.query(Group).count() == 1


def test_session_rolls_back_on_exception(db):
    with pytest.raises(RuntimeError):
        with db.session() as session:
            session.add(Group(group_id="10002", group_name="回滚"))
            raise RuntimeError("boom")
    with db.session() as session:
        assert session.query(Group).count() == 0


def test_sqlite_pragmas_are_applied(db):
    with db.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30000


def test_foreign_keys_reject_orphan_message(db):
    with pytest.raises(IntegrityError):
        with db.session() as session:
            session.execute(
                text(
                    "INSERT INTO messages "
                    "(group_id, message_id, sender_id, sender_name, message_time, "
                    "message_type, text_content, message_segments_json, "
                    "is_self_message, is_recalled, raw_json, created_at) "
                    "VALUES ('missing', 'm', '', '', '2026-10-03 10:00:00', "
                    "'group', '', '[]', 0, 0, '{}', '2026-10-03 10:00:00')"
                )
            )
