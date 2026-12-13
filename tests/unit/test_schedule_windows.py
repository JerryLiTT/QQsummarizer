from __future__ import annotations

from datetime import datetime

from app.core.timezone import (
    day_boundaries,
    hhmm_to_minutes,
    minutes_to_hhmm,
    periods_for_day,
    window_for,
    windows_between,
)


def test_hhmm_helpers():
    assert hhmm_to_minutes("00:00") == 0
    assert hhmm_to_minutes("09:30") == 570
    assert minutes_to_hhmm(570) == "09:30"
    assert minutes_to_hhmm(0) == "00:00"


def test_day_boundaries_use_daily_first_time():
    day = datetime(2026, 12, 13, 0, 0)
    boundaries = day_boundaries(day, 120, 540)
    assert [b.strftime("%H:%M") for b in boundaries] == [
        "09:00",
        "11:00",
        "13:00",
        "15:00",
        "17:00",
        "19:00",
        "21:00",
        "23:00",
    ]


def test_day_boundaries_with_zero_first_time_match_old_grid():
    day = datetime(2026, 12, 13, 0, 0)
    boundaries = day_boundaries(day, 60, 0)
    assert len(boundaries) == 24
    assert boundaries[0] == day
    assert boundaries[-1] == datetime(2026, 12, 13, 23, 0)


def test_periods_for_day_merges_night_into_first_window():
    day = datetime(2026, 12, 13, 0, 0)
    periods = periods_for_day(day, 120, 540)
    # first window starts at yesterday's last emission (23:00) and ends at 09:00
    assert len(periods) == 8
    first = periods[0]
    assert (first.end - first.start).total_seconds() == 10 * 3600
    # every following window is exactly the configured interval
    for previous, current in zip(periods, periods[1:]):
        assert (current.end - current.start).total_seconds() == 120 * 60
        assert previous.end == current.start


def test_periods_for_day_with_zero_first_time_matches_hourly_grid():
    day = datetime(2026, 12, 13, 0, 0)
    periods = periods_for_day(day, 60, 0)
    assert len(periods) == 24
    for previous, current in zip(periods, periods[1:]):
        assert (current.end - current.start).total_seconds() == 3600
        assert previous.end == current.start


def test_window_for_moment_uses_schedule():
    # 2026-12-13 10:30 local (UTC+8 -> 02:30 UTC) sits inside the 09:00-11:00 window
    moment = datetime(2026, 12, 13, 2, 30)
    period = window_for(moment, 120, 540)
    assert (period.end - period.start).total_seconds() == 120 * 60


def test_windows_between_spans_days():
    start = datetime(2026, 12, 13, 0, 0)
    end = datetime(2026, 12, 15, 12, 0)
    windows = windows_between(start, end, 720, 540)
    assert windows
    for previous, current in zip(windows, windows[1:]):
        assert previous.end <= current.start
    assert all(window.end <= end for window in windows)
