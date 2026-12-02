from __future__ import annotations

import asyncio
import time
from typing import Any

DEFAULT_LOGIN_MARKERS = [
    "text=扫码登录",
    "text=手机号登录",
    "text=登录/注册",
    "text=登录 / 注册",
    "button:has-text('登录')",
    "text=Sign in",
    "text=Log in",
]

DEFAULT_ERROR_MARKERS = [
    "text=网络异常",
    "text=服务繁忙",
    "text=请求失败",
    "text=请稍后再试",
    "text=系统繁忙",
]

# Upper bound for scanning matches of a single selector. SPAs often prerender
# hidden copies of the login form, so checking only the first match produces
# false negatives.
_MAX_MATCHES = 10


async def is_visible(locator: Any) -> bool:
    try:
        return await locator.first.is_visible()
    except Exception:
        return False


async def _any_match_visible(locator: Any, *, last: bool = False) -> bool:
    try:
        count = await locator.count()
    except Exception:
        return False
    limit = min(count, _MAX_MATCHES)
    indexes = range(count - 1, count - 1 - limit, -1) if last else range(limit)
    for index in indexes:
        try:
            if await locator.nth(index).is_visible():
                return True
        except Exception:
            continue
    return False


async def find_visible(page: Any, selectors: list[str]) -> Any | None:
    """Return the first visible match across selectors, without waiting."""
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
        except Exception:
            continue
        for index in range(min(count, _MAX_MATCHES)):
            try:
                candidate = locator.nth(index)
                if await candidate.is_visible():
                    return candidate
            except Exception:
                continue
    return None


async def any_visible(page: Any, selectors: list[str]) -> bool:
    for selector in selectors:
        try:
            if await _any_match_visible(page.locator(selector)):
                return True
        except Exception:
            continue
    return False


def _matches_url(page: Any, fragments: list[str]) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    return any(fragment and fragment.lower() in url for fragment in fragments)


async def wait_for_any(
    page: Any,
    selectors: list[str],
    *,
    timeout_ms: int,
    poll_seconds: float = 0.5,
    last: bool = False,
) -> Any | None:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for selector in selectors:
            try:
                locator = page.locator(selector)
                count = await locator.count()
            except Exception:
                continue
            limit = min(count, _MAX_MATCHES)
            indexes = (
                range(count - 1, count - 1 - limit, -1) if last else range(limit)
            )
            for index in indexes:
                try:
                    candidate = locator.nth(index)
                    if await candidate.is_visible():
                        return candidate
                except Exception:
                    continue
        await asyncio.sleep(poll_seconds)
    return None


async def login_required(
    page: Any,
    markers: list[str] | None = None,
    url_fragments: list[str] | None = None,
) -> bool:
    if url_fragments and _matches_url(page, url_fragments):
        return True
    return await any_visible(page, markers or DEFAULT_LOGIN_MARKERS)


async def provider_error_visible(page: Any, markers: list[str] | None = None) -> bool:
    return await any_visible(page, markers or DEFAULT_ERROR_MARKERS)
