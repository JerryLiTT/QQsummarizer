from __future__ import annotations

from datetime import timedelta

from app.services.retention_service import months_ago
from tests.support import beijing, utc


def test_months_ago_clamps_end_of_month():
    assert months_ago(beijing(2026, 3, 31, 12, 0), 1) == beijing(2026, 2, 28, 12, 0)


def test_months_ago_handles_leap_year():
    assert months_ago(beijing(2024, 3, 31, 8, 30), 1) == beijing(2024, 2, 29, 8, 30)


def test_months_ago_crosses_year_boundary():
    assert months_ago(beijing(2026, 1, 15, 0, 0), 2) == beijing(2025, 11, 15, 0, 0)


def test_months_ago_uses_beijing_calendar_not_utc():
    # 2026-03-01 00:30 Beijing == 2026-02-28 16:30 UTC; one month back must
    # land on 2026-02-01 Beijing, not on 2026-01-28.
    moment = beijing(2026, 3, 1, 0, 30)
    assert utc(2026, 2, 28, 16, 30) == moment
    assert months_ago(moment, 1) == beijing(2026, 2, 1, 0, 30)


def test_months_ago_zero_is_identity():
    moment = beijing(2026, 10, 3, 12, 0)
    assert months_ago(moment, 0) == moment


def test_retention_cutoffs_are_ordered():
    now = beijing(2026, 10, 29, 12, 0)
    messages = months_ago(now, 2)
    media = months_ago(now, 2)
    tasks = months_ago(now, 6)
    assert tasks < messages == media < now
    assert timedelta(days=50) < now - messages < timedelta(days=70)
    assert timedelta(days=170) < now - tasks < timedelta(days=200)
