from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from adapters import ConfigurationFailure  # noqa: E402
from qq_summary import rules_for  # noqa: E402
from state import Ledger, Rule, next_daily_boundary  # noqa: E402


def local_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute).timestamp())


def test_next_daily_boundary_follows_daily_grid():
    T, N = 540, 120
    # 08:00 -> 09:00, 09:00 -> 11:00
    assert next_daily_boundary(local_ts(2026, 12, 1, 8, 0), N, T) == local_ts(2026, 12, 1, 9, 0)
    assert next_daily_boundary(local_ts(2026, 12, 1, 9, 0), N, T) == local_ts(2026, 12, 1, 11, 0)
    # 最后一个当天边界（23:00）之后跨到次日 09:00
    assert next_daily_boundary(local_ts(2026, 12, 1, 23, 0), N, T) == local_ts(2026, 12, 2, 9, 0)
    assert next_daily_boundary(local_ts(2026, 12, 1, 23, 30), N, T) == local_ts(2026, 12, 2, 9, 0)


def test_enqueue_without_daily_first_keeps_interval_windows(tmp_path):
    start = local_ts(2026, 12, 1, 8, 0)
    rule = Rule(group_id="123", interval_minutes=120, start=start)
    now = local_ts(2026, 12, 1, 23, 0)
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.enqueue(rule, now)
        windows = sorted((job["start"], job["end"]) for job in ledger.recent("123", limit=50))
    seconds = 120 * 60
    assert windows == [(start + k * seconds, start + (k + 1) * seconds) for k in range(7)]


def test_enqueue_with_daily_first_uses_grid_windows(tmp_path):
    start = local_ts(2026, 12, 1, 8, 0)
    rule = Rule(group_id="123", interval_minutes=120, start=start, daily_first_minutes=540)
    now = local_ts(2026, 12, 1, 23, 0)
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.enqueue(rule, now)
        jobs = ledger.recent("123", limit=50)
        windows = sorted((job["start"], job["end"]) for job in jobs)
        assert all(json.loads(job["rule_json"]).get("daily_first_minutes") == 540 for job in jobs)
    boundaries = [local_ts(2026, 12, 1, 9, 0) + i * 7200 for i in range(8)]
    expected = [(start, boundaries[0])] + [
        (boundaries[i], boundaries[i + 1]) for i in range(len(boundaries) - 1)
    ]
    assert windows == expected


def test_rules_for_validates_daily_first_minutes():
    roster = [{"group_id": "123"}]
    assert rules_for({"defaults": {"daily_first_minutes": 540}}, roster)[0].daily_first_minutes == 540
    assert rules_for({}, roster)[0].daily_first_minutes is None
    for bad in (-1, 1440, 1.5, "540", True, False, []):
        with pytest.raises(ConfigurationFailure):
            rules_for({"defaults": {"daily_first_minutes": bad}}, roster)
