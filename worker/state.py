from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class Rule:
    group_id: str
    interval_minutes: int
    title: str = ""
    start: int | None = None
    focus: tuple[str, ...] = ()
    delivery: str = "archive"
    recipient: str = ""
    empty_notice: bool = False
    instructions: str = ""
    daily_first_minutes: int | None = None

    @property
    def destination(self) -> tuple[str, str]:
        return self.delivery, self.group_id if self.delivery == "group" else self.recipient


SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    group_id TEXT PRIMARY KEY,
    next_start INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS intervals (
    group_id TEXT NOT NULL,
    start INTEGER NOT NULL,
    seconds INTEGER NOT NULL,
    PRIMARY KEY (group_id, start)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    group_id TEXT NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    rule_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending_fetch',
    next_at INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    input_json TEXT,
    message_count INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    rendered TEXT,
    parts_json TEXT,
    next_part INTEGER NOT NULL DEFAULT 0,
    UNIQUE (group_id, start, end)
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs (group_id, state, next_at, start);
CREATE TABLE IF NOT EXISTS chunks (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (job_id, name)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_archive_jobs (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    is_auto INTEGER NOT NULL CHECK (is_auto IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS dashboard_archive_results (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    rendered TEXT,
    PRIMARY KEY (job_id, revision)
);
"""
DUE_STATES = (
    "pending_fetch", "fetch_retry", "ready", "ai_retry", "pending_send", "send_retry",
)
UPDATE_FIELDS = {
    "state", "next_at", "attempts", "note", "input_json", "message_count",
    "result_json", "rendered", "parts_json", "next_part",
}


def stored_rule(rule: Rule) -> str:
    data = asdict(rule)
    # Current model instructions are read from config. Keep this row readable by older runners.
    del data["instructions"]
    return json.dumps(data, ensure_ascii=False)


def next_daily_boundary(cursor: int, interval_minutes: int, daily_first_minutes: int) -> int:
    """下一个每日网格边界（epoch 秒）。"""
    local = datetime.fromtimestamp(cursor)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    step = timedelta(minutes=interval_minutes)
    first = midnight + timedelta(minutes=daily_first_minutes)
    day_end = midnight + timedelta(days=1)
    if local < first:
        boundary = first
    else:
        boundary = first + ((local - first) // step + 1) * step
    if boundary < day_end:
        return int(boundary.timestamp())
    return int((day_end + timedelta(minutes=daily_first_minutes)).timestamp())


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def enqueue(self, rule: Rule, now: int, limit: int = 12) -> None:
        with self.db:
            existing = self.db.execute(
                "SELECT next_start FROM schedules WHERE group_id=?", (rule.group_id,)
            ).fetchone()
            if existing is None:
                cursor = rule.start if rule.start is not None else now - now % 60
                self.db.execute("INSERT INTO schedules VALUES (?, ?)", (rule.group_id, cursor))
                self.db.execute(
                    "INSERT INTO intervals VALUES (?, ?, ?)",
                    (rule.group_id, cursor, rule.interval_minutes * 60),
                )
            else:
                cursor = existing["next_start"]

            intervals = self._adjust_intervals(rule, now)
            for _ in range(limit):
                active = next(interval for interval in reversed(intervals) if interval["start"] <= cursor)
                if rule.daily_first_minutes is not None:
                    end = next_daily_boundary(cursor, rule.interval_minutes, rule.daily_first_minutes)
                else:
                    end = cursor + active["seconds"]
                if end > now:
                    break
                self.db.execute(
                    "INSERT OR IGNORE INTO jobs (group_id, start, end, rule_json) VALUES (?, ?, ?, ?)",
                    (rule.group_id, cursor, end, stored_rule(rule)),
                )
                cursor = end
            self.db.execute(
                "UPDATE schedules SET next_start=? WHERE group_id=?", (cursor, rule.group_id)
            )

    def _intervals(self, group_id: str) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT start, seconds FROM intervals WHERE group_id=? ORDER BY start", (group_id,)
        ))

    def _adjust_intervals(self, rule: Rule, now: int) -> list[sqlite3.Row]:
        intervals = self._intervals(rule.group_id)
        latest = intervals[-1]
        requested = rule.interval_minutes * 60
        if latest["seconds"] == requested:
            return intervals
        if latest["start"] > now and len(intervals) > 1 and intervals[-2]["seconds"] == requested:
            self.db.execute(
                "DELETE FROM intervals WHERE group_id=? AND start=?", (rule.group_id, latest["start"])
            )
        else:
            start, old_seconds = latest["start"], latest["seconds"]
            elapsed = max(0, now - start)
            boundary = start + ((elapsed + old_seconds - 1) // old_seconds) * old_seconds
            self.db.execute(
                "INSERT OR REPLACE INTO intervals VALUES (?, ?, ?)",
                (rule.group_id, boundary, requested),
            )
        return self._intervals(rule.group_id)

    def recover(self) -> None:
        with self.db:
            self.db.execute("UPDATE jobs SET state='pending_fetch' WHERE state='fetching'")
            self.db.execute("UPDATE jobs SET state='ready' WHERE state='generating'")
            self.db.execute(
                "UPDATE jobs SET state='send_uncertain', note='发送时进程退出，需要核对 QQ 结果' "
                "WHERE state='sending'"
            )

    def retry_blocked(self) -> None:
        with self.db:
            for phase, state in (
                ("fetch", "pending_fetch"), ("ai", "ready"), ("send", "pending_send"),
            ):
                self.db.execute(
                    "UPDATE jobs SET state=?, attempts=0, next_at=0, note='' WHERE state=?",
                    (state, phase + "_blocked"),
                )

    def due(self, group_ids: set[str], now: int, limit: int = 8) -> list[sqlite3.Row]:
        groups = tuple(sorted(group_ids)) or ("",)
        group_marks = ",".join("?" for _ in groups)
        state_marks = ",".join("?" for _ in DUE_STATES)
        return list(self.db.execute(
            f"SELECT * FROM jobs WHERE (group_id IN ({group_marks}) OR id IN "
            f"(SELECT job_id FROM dashboard_archive_jobs)) AND state IN ({state_marks}) "
            "AND next_at<=? ORDER BY next_at, start, group_id LIMIT ?",
            (*groups, *DUE_STATES, now, limit),
        ))

    def window(self, group_id: str, start: int, end: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM jobs WHERE group_id=? AND start=? AND end=?", (group_id, start, end),
        ).fetchone()

    def scheduled_window(self, rule: Rule, start: int, end: int, now: int) -> bool:
        schedule = self.db.execute(
            "SELECT next_start FROM schedules WHERE group_id=?", (rule.group_id,),
        ).fetchone()
        cursor = rule.start if rule.start is not None else now - now % 60
        anchor, seconds = cursor, rule.interval_minutes * 60
        if schedule is not None:
            cursor = schedule["next_start"]
            # Interval edits take effect at a boundary at or after now. A closed window
            # still follows the interval already saved for its start.
            interval = self.db.execute(
                "SELECT start, seconds FROM intervals WHERE group_id=? AND start<=? ORDER BY start DESC LIMIT 1",
                (rule.group_id, start),
            ).fetchone()
            if interval is not None:
                anchor, seconds = interval["start"], interval["seconds"]
        return start >= cursor and end - start == seconds and (start - anchor) % seconds == 0

    def enqueue_archive(self, rule: Rule, start: int, end: int) -> int:
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO jobs (group_id, start, end, rule_json) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(group_id, start, end) DO NOTHING",
                (rule.group_id, start, end, stored_rule(rule)),
            )
            if cursor.rowcount:
                self.db.execute(
                    "INSERT INTO dashboard_archive_jobs (job_id, is_auto) VALUES (?, 0)",
                    (cursor.lastrowid,),
                )
                return cursor.lastrowid
            return self.window(rule.group_id, start, end)["id"]

    def reset_dashboard_job(self, job_id: int, *, regenerate: bool) -> None:
        with self.db:
            if regenerate:
                self.db.execute(
                    "INSERT OR IGNORE INTO dashboard_archive_jobs (job_id, is_auto) VALUES (?, 1)",
                    (job_id,),
                )
            self._update(job_id, {
                "state": "pending_fetch" if regenerate else "cancelled",
                "input_json": None, "attempts": 0, "next_at": 0, "note": "" if regenerate else "已取消",
            })
            self.db.execute("DELETE FROM chunks WHERE job_id=?", (job_id,))

    def recent(self, group_id: str | None = None, limit: int = 15) -> list[sqlite3.Row]:
        if group_id is None:
            statement, parameters = "SELECT * FROM jobs", ()
        else:
            statement, parameters = "SELECT * FROM jobs WHERE group_id=?", (group_id,)
        return list(self.db.execute(
            statement + " ORDER BY start DESC, id DESC LIMIT ?", (*parameters, limit)
        ))

    def latest_result(self, group_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM jobs WHERE group_id=? AND result_json IS NOT NULL ORDER BY end DESC LIMIT 1",
            (group_id,),
        ).fetchone()

    def job(self, job_id: int) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def _update(self, job_id: int, fields: dict) -> None:
        if not fields or not set(fields) <= UPDATE_FIELDS:
            raise ValueError("unsupported ledger update")
        assignments = ", ".join(f"{key}=?" for key in fields)
        self.db.execute(f"UPDATE jobs SET {assignments} WHERE id=?", (*fields.values(), job_id))

    def update(self, job_id: int, **fields) -> None:
        with self.db:
            self._update(job_id, fields)

    def save_result(self, job_id: int, **fields) -> None:
        with self.db:
            if fields.get("state") == "archived":
                self.db.execute(
                    "INSERT INTO dashboard_archive_results (job_id, revision, result_json, rendered) "
                    "SELECT j.id, a.revision, j.result_json, j.rendered FROM jobs j "
                    "JOIN dashboard_archive_jobs a ON a.job_id=j.id WHERE j.id=? AND j.result_json IS NOT NULL",
                    (job_id,),
                )
                self.db.execute(
                    "UPDATE dashboard_archive_jobs SET revision=revision+1 WHERE job_id=? AND EXISTS "
                    "(SELECT 1 FROM dashboard_archive_results WHERE job_id=? AND revision=dashboard_archive_jobs.revision)",
                    (job_id, job_id),
                )
            self._update(job_id, dict(fields, input_json=None, attempts=0, next_at=0, note=""))
            self.db.execute("DELETE FROM chunks WHERE job_id=?", (job_id,))

    def chunk(self, job_id: int, name: str) -> str | None:
        row = self.db.execute("SELECT text FROM chunks WHERE job_id=? AND name=?", (job_id, name)).fetchone()
        return row["text"] if row else None

    def save_chunk(self, job_id: int, name: str, text: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO chunks VALUES (?, ?, ?)", (job_id, name, text))

    def get_setting(self, key: str, fallback=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else fallback

    def set_setting(self, key: str, value) -> None:
        self.set_settings({key: value})

    def set_settings(self, settings: dict) -> None:
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO settings VALUES (?, ?)",
                ((key, json.dumps(value, ensure_ascii=False)) for key, value in settings.items()),
            )
