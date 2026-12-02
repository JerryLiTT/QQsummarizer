from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from app.core.exceptions import ProviderUnavailable

logger = logging.getLogger(__name__)

DEFAULT_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]

# Headed automation runs off-screen so scheduled summaries don't steal focus.
# The occlusion flags keep Chromium rendering while its window is off-screen.
OFFSCREEN_ARGS = [
    "--window-position=-32000,-32000",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
]


class BrowserPool:
    """One persistent Chromium profile per AI provider, multiple pages per profile.

    A profile directory must never be opened by two browser processes at once,
    so all access goes through this single pool. Page concurrency is capped by
    a semaphore driven by the admin-configurable ``max_browser_pages`` value.
    """

    def __init__(
        self,
        profiles_dir: Path,
        *,
        max_pages: int,
        headless: bool = True,
    ) -> None:
        self._profiles_dir = profiles_dir
        self._max_pages = max(1, max_pages)
        self._headless = headless
        self._playwright: Any = None
        self._contexts: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._semaphore: asyncio.Semaphore | None = None
        self._login_pages: dict[str, Any] = {}
        self._started = False
        self.unavailable_reason = ""

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_pages)
        try:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._started = True
        except Exception as exc:  # Playwright or browsers missing
            self.unavailable_reason = (
                "Playwright 浏览器不可用，请运行 scripts/install.ps1 安装 Chromium："
                f"{type(exc).__name__}: {exc}"
            )
            logger.error(self.unavailable_reason)
            raise ProviderUnavailable(self.unavailable_reason) from exc

    async def stop(self) -> None:
        for page in list(self._login_pages.values()):
            try:
                await page.close()
            except Exception:
                pass
        self._login_pages.clear()
        for provider, context in list(self._contexts.items()):
            try:
                await context.close()
            except Exception:
                logger.debug("关闭浏览器上下文失败: %s", provider, exc_info=True)
        self._contexts.clear()
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                logger.debug("停止 Playwright 失败", exc_info=True)
        self._playwright = None
        self._started = False

    def _profile_dir(self, provider: str) -> Path:
        path = self._profiles_dir / provider
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _lock(self, provider: str) -> asyncio.Lock:
        if provider not in self._locks:
            self._locks[provider] = asyncio.Lock()
        return self._locks[provider]

    def _forget_context(self, provider: str, context: Any) -> None:
        if self._contexts.get(provider) is context:
            self._contexts.pop(provider, None)
            logger.warning(
                "%s 浏览器上下文已关闭，将在下次 AI 调用时自动重建", provider
            )

    async def _drop_context(self, provider: str, context: Any | None = None) -> None:
        if context is None:
            context = self._contexts.get(provider)
        if context is None:
            return
        self._forget_context(provider, context)
        try:
            await context.close()
        except Exception:
            logger.debug("关闭失效浏览器上下文失败: %s", provider, exc_info=True)

    async def reset(self, provider: str) -> None:
        """Discard a provider's browser so the next call starts a fresh one."""
        async with self._lock(provider):
            await self._drop_context(provider)
            page = self._login_pages.pop(provider, None)
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass

    async def _get_context(
        self, provider: str, *, headless: bool | None = None, onscreen: bool = False
    ):
        await self.start()
        target_headless = self._headless if headless is None else headless
        mode = (target_headless, False if target_headless else onscreen)
        async with self._lock(provider):
            context = self._contexts.get(provider)
            if context is not None:
                if getattr(context, "_qqs_mode", None) == mode:
                    return context
                await self._drop_context(provider, context)
            assert self._playwright is not None
            context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir(provider)),
                headless=target_headless,
                args=DEFAULT_ARGS + ([] if target_headless or onscreen else OFFSCREEN_ARGS),
                viewport={"width": 1440, "height": 1000},
            )
            context._qqs_mode = mode  # type: ignore[attr-defined]
            self._contexts[provider] = context
            context.on(
                "close",
                lambda _closed, p=provider, c=context: self._forget_context(p, c),
            )
            return context

    @asynccontextmanager
    async def page(self, provider: str, *, headless: bool | None = None):
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_pages)
        async with self._semaphore:
            for attempt in range(2):
                context = await self._get_context(provider, headless=headless)
                try:
                    page = await context.new_page()
                    break
                except Exception:
                    if attempt:
                        raise
                    # The browser process may have died while idle; rebuild once.
                    await self._drop_context(provider, context)
            page.set_default_timeout(30_000)
            try:
                yield page
            finally:
                try:
                    await page.close()
                except Exception:
                    logger.debug("关闭 AI 页面失败", exc_info=True)

    async def open_manual_login(self, provider: str, url: str) -> Any:
        """Open a headed window for the user and keep it open."""
        existing = self._login_pages.pop(provider, None)
        if existing is not None:
            try:
                await existing.close()
            except Exception:
                pass
        for attempt in range(2):
            context = await self._get_context(provider, headless=False, onscreen=True)
            try:
                page = await context.new_page()
                break
            except Exception:
                if attempt:
                    raise
                await self._drop_context(provider, context)
        page.set_default_timeout(30_000)
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            await page.bring_to_front()
        except Exception:
            logger.debug("无法将登录窗口置前", exc_info=True)
        self._login_pages[provider] = page
        return page

    async def active_login_page(self, provider: str) -> Any:
        return self._login_pages.get(provider)

    async def close_manual_login(self, provider: str) -> None:
        page = self._login_pages.pop(provider, None)
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        context = self._contexts.pop(provider, None)
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
