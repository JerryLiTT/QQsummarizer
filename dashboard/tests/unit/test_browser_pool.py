from __future__ import annotations

import asyncio
from pathlib import Path

from app.ai.browser_pool import BrowserPool


class TargetClosedError(Exception):
    pass


class FakePage:
    def set_default_timeout(self, _value: int) -> None:
        pass

    async def close(self) -> None:
        pass


class FakeContext:
    def __init__(self, *, fail_new_page: bool = False) -> None:
        self.fail_new_page = fail_new_page
        self.closed = False
        self.handlers: dict[str, object] = {}

    def on(self, event: str, handler: object) -> None:
        self.handlers[event] = handler

    async def new_page(self) -> FakePage:
        if self.fail_new_page:
            raise TargetClosedError("Target page, context or browser has been closed")
        return FakePage()

    async def close(self) -> None:
        self.closed = True
        handler = self.handlers.get("close")
        if handler is not None:
            handler(self)


class FakeChromium:
    def __init__(self) -> None:
        self.contexts: list[FakeContext] = []

    async def launch_persistent_context(self, **_kwargs: object) -> FakeContext:
        context = FakeContext()
        self.contexts.append(context)
        return context


class FakePlaywright:
    def __init__(self) -> None:
        self.chromium = FakeChromium()


def _pool(tmp_path: Path) -> tuple[BrowserPool, FakePlaywright]:
    pool = BrowserPool(tmp_path, max_pages=2, headless=False)
    playwright = FakePlaywright()
    pool._playwright = playwright
    pool._started = True
    pool._semaphore = asyncio.Semaphore(2)
    return pool, playwright


def test_dead_context_is_rebuilt_on_next_page(tmp_path):
    pool, playwright = _pool(tmp_path)
    dead = FakeContext(fail_new_page=True)
    dead._qqs_mode = (False, False)  # type: ignore[attr-defined]
    pool._contexts["deepseek"] = dead

    async def scenario() -> None:
        async with pool.page("deepseek", headless=False) as page:
            assert isinstance(page, FakePage)

    asyncio.run(scenario())

    assert dead.closed is True
    assert len(playwright.chromium.contexts) == 1
    assert pool._contexts["deepseek"] is playwright.chromium.contexts[0]


def test_closed_context_is_forgotten(tmp_path):
    pool, playwright = _pool(tmp_path)

    async def scenario() -> FakeContext:
        async with pool.page("deepseek", headless=False):
            context = pool._contexts["deepseek"]
            await context.close()
            return context

    asyncio.run(scenario())

    assert "deepseek" not in pool._contexts
    assert playwright.chromium.contexts[0].closed is True
