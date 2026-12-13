from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import get_settings


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime

    @property
    def key(self) -> tuple[datetime, datetime]:
        return (self.start, self.end)


def local_zone() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def now_utc() -> datetime:
    """Naive UTC timestamp, the canonical storage format."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def as_local(value: datetime) -> datetime:
    return as_utc_naive(value).replace(tzinfo=timezone.utc).astimezone(local_zone())


def local_to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=local_zone())
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def parse_epoch(value: object) -> datetime:
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return now_utc()
    return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(tzinfo=None)


def period_for(moment: datetime, period_minutes: int) -> Period:
    """Aligned period containing ``moment`` (naive UTC), anchored at local midnight."""
    if period_minutes <= 0:
        raise ValueError("period_minutes must be positive")
    local = as_local(moment)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_minutes = int((local - midnight).total_seconds() // 60)
    index = elapsed_minutes // period_minutes
    start_local = midnight + timedelta(minutes=index * period_minutes)
    end_local = start_local + timedelta(minutes=period_minutes)
    return Period(local_to_utc(start_local), local_to_utc(end_local))


def previous_period(period: Period, period_minutes: int) -> Period:
    return period_for(period.start - timedelta(seconds=1), period_minutes)


def hhmm_to_minutes(value: str) -> int:
    """Parse ``HH:MM`` into minutes since midnight; raises ValueError when invalid."""
    hours_text, minutes_text = str(value).strip().split(":")
    hours = int(hours_text)
    minutes = int(minutes_text)
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValueError(f"invalid time: {value!r}")
    return hours * 60 + minutes


def minutes_to_hhmm(minutes: int) -> str:
    """Format minutes since midnight as ``HH:MM``."""
    total = int(minutes)
    return f"{total // 60:02d}:{total % 60:02d}"


def _validate_schedule_args(period_minutes: int, daily_first_minutes: int) -> None:
    if period_minutes <= 0:
        raise ValueError("period_minutes must be positive")
    if not 0 <= daily_first_minutes < 1440:
        raise ValueError("daily_first_minutes must be in 0..1439")


def day_boundaries(
    day_start_local: datetime,
    period_minutes: int,
    daily_first_minutes: int,
) -> list[datetime]:
    """Emission times (local naive) for one local day: T, T+N, T+2N, ... below 24:00."""
    _validate_schedule_args(period_minutes, daily_first_minutes)
    day_start_local = day_start_local.replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    day_end_local = day_start_local + timedelta(days=1)
    result: list[datetime] = []
    current = day_start_local + timedelta(minutes=daily_first_minutes)
    while current < day_end_local:
        result.append(current)
        current += timedelta(minutes=period_minutes)
    return result


def periods_for_day(
    day_start_local: datetime,
    period_minutes: int,
    daily_first_minutes: int,
) -> list[Period]:
    """Windows (naive UTC) whose end falls on this local day.

    The first window's start is the previous day's last emission time, so the
    night/evening gap before today's first emission is covered by the first
    window without losing messages.
    """
    _validate_schedule_args(period_minutes, daily_first_minutes)
    day_start_local = day_start_local.replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    emissions = day_boundaries(day_start_local, period_minutes, daily_first_minutes)
    previous_emissions = day_boundaries(
        day_start_local - timedelta(days=1), period_minutes, daily_first_minutes
    )
    previous_last = previous_emissions[-1]
    boundaries = [previous_last, *emissions]
    result: list[Period] = []
    for start_local, end_local in zip(boundaries, boundaries[1:]):
        result.append(Period(local_to_utc(start_local), local_to_utc(end_local)))
    return result


def window_for(
    moment: datetime,
    period_minutes: int,
    daily_first_minutes: int,
) -> Period:
    """The schedule window containing ``moment`` (naive UTC)."""
    _validate_schedule_args(period_minutes, daily_first_minutes)
    local = as_local(moment)
    day_start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    emissions = day_boundaries(day_start_local, period_minutes, daily_first_minutes)
    previous_emissions = day_boundaries(
        day_start_local - timedelta(days=1), period_minutes, daily_first_minutes
    )
    previous_last = previous_emissions[-1]
    next_first = day_boundaries(
        day_start_local + timedelta(days=1), period_minutes, daily_first_minutes
    )[0]
    boundaries = [previous_last, *emissions, next_first]
    for start_local, end_local in zip(boundaries, boundaries[1:]):
        if start_local <= local < end_local:
            return Period(local_to_utc(start_local), local_to_utc(end_local))
    # ``local`` always lies inside the constructed span; this line is unreachable.
    raise RuntimeError("unable to locate window for moment")


def windows_between(
    start: datetime,
    end: datetime,
    period_minutes: int,
    daily_first_minutes: int,
) -> list[Period]:
    """Schedule windows fully contained in ``[start, end)`` (across days)."""
    if start >= end:
        return []
    _validate_schedule_args(period_minutes, daily_first_minutes)
    start_local = as_local(start)
    end_local = as_local(end)
    day = start_local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_day = end_local.replace(hour=0, minute=0, second=0, microsecond=0)
    result: list[Period] = []
    cursor_day = day
    while cursor_day <= end_day:
        for period in periods_for_day(cursor_day, period_minutes, daily_first_minutes):
            if period.start >= end:
                return result
            if period.start >= start and period.end <= end:
                result.append(period)
        cursor_day += timedelta(days=1)
    return result


def periods_between(start: datetime, end: datetime, period_minutes: int) -> list[Period]:
    """Aligned periods fully contained in ``[start, end)``."""
    if start >= end:
        return []
    result: list[Period] = []
    cursor = period_for(start, period_minutes)
    if cursor.start < start:
        cursor = Period(cursor.end, cursor.end + timedelta(minutes=period_minutes))
    while cursor.end <= end:
        result.append(cursor)
        cursor = Period(
            cursor.end, cursor.end + timedelta(minutes=period_minutes)
        )
    return result


def format_period_local(period: Period) -> str:
    """Human readable range as required by the spec, e.g. 2026-10-03 16:00-16:59."""
    start_local = as_local(period.start)
    end_local = as_local(period.end) - timedelta(minutes=1)
    date_part = start_local.strftime("%Y-%m-%d")
    if start_local.date() == end_local.date():
        return (
            f"{date_part} {start_local.strftime('%H:%M')}-{end_local.strftime('%H:%M')}"
        )
    return (
        f"{start_local.strftime('%Y-%m-%d %H:%M')}-"
        f"{end_local.strftime('%Y-%m-%d %H:%M')}"
    )


def format_datetime_local(value: datetime | None, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    if value is None:
        return ""
    return as_local(value).strftime(pattern)


def human_size(size: int | None) -> str:
    if size is None:
        return "未知"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


_DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_local_date(value: str) -> datetime:
    """Parse YYYY-MM-DD in the configured timezone into naive UTC."""
    local = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=local_zone())
    return local_to_utc(local)
