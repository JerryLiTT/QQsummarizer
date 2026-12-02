from __future__ import annotations

BASE_DELAY_SECONDS = 60.0
MAX_DELAY_SECONDS = 1800.0


def backoff_seconds(retry_count: int) -> float:
    """Exponential backoff for the n-th retry (1-based)."""
    if retry_count <= 0:
        return BASE_DELAY_SECONDS
    return min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * (2 ** (retry_count - 1)))


def delay_for(retry_count: int, retry_after: float | None) -> float:
    """Honour Graph ``Retry-After`` but never retry faster than the backoff."""
    delay = backoff_seconds(retry_count)
    if retry_after and retry_after > 0:
        delay = max(delay, float(retry_after))
    return min(MAX_DELAY_SECONDS, delay)
