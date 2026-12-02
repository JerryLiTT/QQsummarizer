from __future__ import annotations

import hashlib
import uuid
from datetime import datetime


def _timestamp(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat()


def summary_version_set(versions: list[tuple[str, int]]) -> str:
    """Stable digest of ``(group_id, summary_version)`` pairs."""
    if not versions:
        return "none"
    ordered = sorted({(str(group_id), int(version)) for group_id, version in versions})
    raw = "|".join(f"{group_id}:{version}" for group_id, version in ordered)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def auto_key(
    subscription_id: int,
    period_start: datetime,
    period_end: datetime,
    versions: list[tuple[str, int]],
) -> str:
    return (
        f"email:{subscription_id}:{_timestamp(period_start)}:"
        f"{_timestamp(period_end)}:{summary_version_set(versions)}"
    )


def manual_key(
    subscription_id: int,
    period_start: datetime,
    period_end: datetime,
    versions: list[tuple[str, int]],
) -> str:
    return (
        f"email-manual:{subscription_id}:{_timestamp(period_start)}:"
        f"{_timestamp(period_end)}:{summary_version_set(versions)}:"
        f"{uuid.uuid4().hex[:12]}"
    )
