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
