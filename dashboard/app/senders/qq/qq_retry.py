from __future__ import annotations


def backoff_seconds(retry_count: int, *, base: int = 30, cap: int = 1800) -> int:
    """Delay before the next QQ retry (1-based retry count)."""
    if retry_count <= 0:
        return base
    return min(cap, base * (2 ** (retry_count - 1)))
