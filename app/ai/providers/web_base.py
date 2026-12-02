from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.ai.base import ProviderConfig
from app.ai.login_detector import (
    DEFAULT_ERROR_MARKERS,
    DEFAULT_LOGIN_MARKERS,
    any_visible,
    find_visible,
    login_required,
)
from app.core.exceptions import (
    ProviderError,
    ProviderLoginRequired,
    ProviderTimeout,
    ProviderUnavailable,
)

logger = logging.getLogger(__name__)


class GenericWebProvider:
    """Drives a web chat UI through DOM state, never through screen coordinates.

    The flow is deliberately conservative: a result is only returned after a new
    assistant message appears and its text stops changing. Anything else is
    reported as a failure rather than being treated as a successful summary.
    """

    name = "web"
    display_name = "Web AI"

    DEFAULT_INPUTS = ["textarea", "div[contenteditable='true']"]
    DEFAULT_ASSISTANTS = [".markdown", "[class*='markdown']"]
    DEFAULT_STOPS = [
        "button:has-text('停止')",
        "div[role='button']:has-text('停止')",
        "text=停止生成",
    ]
    DEFAULT_ERRORS = DEFAULT_ERROR_MARKERS
    DEFAULT_LOGIN = DEFAULT_LOGIN_MARKERS
    DEFAULT_LOGIN_URLS: list[str] = []

    def selectors(self, cfg: ProviderConfig) -> dict[str, Any]:
        base: dict[str, Any] = {
            "input": list(self.DEFAULT_INPUTS),
            "send": [],
            "assistant": list(self.DEFAULT_ASSISTANTS),
            "stop": list(self.DEFAULT_STOPS),
            "errors": list(self.DEFAULT_ERRORS),
            "login": list(self.DEFAULT_LOGIN),
            "login_urls": list(self.DEFAULT_LOGIN_URLS),
        }
        overrides = cfg.selectors or {}
        for key, value in overrides.items():
            if isinstance(value, str):
                base[key] = [value]
            elif isinstance(value, list):
                base[key] = [str(item) for item in value]
        return base

    async def _open(self, page: Any, cfg: ProviderConfig) -> None:
        try:
            await page.goto(cfg.url, wait_until="domcontentloaded", timeout=cfg.page_timeout_ms)
            await page.wait_for_timeout(800)
        except Exception as exc:
            raise ProviderUnavailable(
                f"{self.display_name} 页面无法打开: {type(exc).__name__}"
            ) from exc

    async def _login_state(self, page: Any, selectors: dict[str, Any]) -> bool:
        return await login_required(
            page, selectors["login"], selectors.get("login_urls") or []
        )

    async def _resolve_page(
        self, page: Any, selectors: dict[str, Any], timeout_ms: int
    ) -> tuple[str, Any | None]:
        """Wait until the page clearly shows either a composer or a login wall.

        Doubao renders the composer while logged out and shows its header
        login button slightly later, so a visible input is only trusted after
        it stays visible for a short settle window with no login markers.
        """
        deadline = time.monotonic() + timeout_ms / 1000
        input_since: float | None = None
        input_box: Any | None = None
        while True:
            if await self._login_state(page, selectors):
                return "login", None
            box = await find_visible(page, selectors["input"])
            if box is not None:
                if input_since is None:
                    input_since = time.monotonic()
                    input_box = box
                elif time.monotonic() - input_since >= 1.5:
                    if await self._login_state(page, selectors):
                        return "login", None
                    return "input", input_box
            else:
                input_since = None
            if time.monotonic() >= deadline:
                if input_since is not None:
                    return "input", input_box
                return "none", None
            await asyncio.sleep(0.5)

    async def page_logged_in(self, page: Any, cfg: ProviderConfig) -> bool:
        """Check an already-open page (e.g. the manual login window)."""
        state, _ = await self._resolve_page(page, self.selectors(cfg), 5_000)
        return state == "input"

    async def _assistant_texts(self, page: Any, selectors: dict[str, Any]) -> list[str]:
        texts: list[str] = []
        for selector in selectors["assistant"]:
            try:
                locator = page.locator(selector)
                count = await locator.count()
                if count == 0:
                    continue
                values = await locator.all_inner_texts()
                if any(value.strip() for value in values):
                    texts = [value for value in values]
                    break
            except Exception:
                continue
        return texts

    async def complete(self, prompt: str, cfg: ProviderConfig, pool: Any) -> str:
        selectors = self.selectors(cfg)
        async with pool.page(self.name, headless=cfg.headless) as page:
            await self._open(page, cfg)
            state, input_box = await self._resolve_page(
                page, selectors, cfg.page_timeout_ms
            )
            if state == "login":
                raise ProviderLoginRequired(f"{self.display_name} 需要重新登录")
            if input_box is None:
                raise ProviderUnavailable(
                    f"{self.display_name} 页面未找到输入框，可能页面结构变化或加载失败"
                    f"（当前地址 {page.url}）"
                )

            before_texts = await self._assistant_texts(page, selectors)
            baseline_last = before_texts[-1] if before_texts else ""
            before_count = len(before_texts)

            try:
                await input_box.click()
                await input_box.fill(prompt)
            except Exception as exc:
                raise ProviderUnavailable(
                    f"{self.display_name} 无法填写输入框: {type(exc).__name__}"
                ) from exc

            send_selectors = selectors.get("send") or []
            sent = False
            for selector in send_selectors:
                try:
                    button = page.locator(selector).last
                    if await button.is_visible():
                        await button.click()
                        sent = True
                        break
                except Exception:
                    continue
            if not sent:
                try:
                    await input_box.press("Enter")
                except Exception:
                    # Long prompts can re-render the composer and detach the
                    # element mid-press; retry through the keyboard.
                    try:
                        await input_box.click(timeout=5_000)
                        await page.keyboard.press("Enter")
                    except Exception as exc:
                        raise ProviderUnavailable(
                            f"{self.display_name} 无法提交消息: {type(exc).__name__}"
                        ) from exc

            timeout_seconds = cfg.reply_timeout_ms / 1000
            deadline = time.monotonic() + timeout_seconds
            last_text = ""
            last_change = time.monotonic()
            seen = False
            poll = 0.5
            checks = 0
            while time.monotonic() < deadline:
                checks += 1
                if checks % 6 == 0:
                    if await self._login_state(page, selectors):
                        raise ProviderLoginRequired(
                            f"{self.display_name} 需要重新登录"
                        )
                texts = await self._assistant_texts(page, selectors)
                current = ""
                if len(texts) > before_count and texts[-1].strip():
                    current = texts[-1].strip()
                elif texts and texts[-1].strip() and texts[-1] != baseline_last:
                    current = texts[-1].strip()
                    seen = True
                if current:
                    seen = True
                    if current != last_text:
                        last_text = current
                        last_change = time.monotonic()
                    else:
                        stop_visible = await any_visible(page, selectors["stop"])
                        if (
                            not stop_visible
                            and time.monotonic() - last_change >= cfg.stable_seconds
                        ):
                            return last_text
                if not seen and await any_visible(page, selectors["errors"]):
                    raise ProviderError(
                        f"{self.display_name} 页面提示服务异常，未获取到有效回复"
                    )
                await asyncio.sleep(poll)
            if last_text:
                # Text exists but never stabilised; refusing it avoids partial answers.
                raise ProviderTimeout(
                    f"{self.display_name} 回复在 {int(timeout_seconds)} 秒内未完成"
                )
            raise ProviderTimeout(
                f"{self.display_name} 在 {int(timeout_seconds)} 秒内没有返回内容"
            )

    async def check_login(self, cfg: ProviderConfig, pool: Any) -> bool:
        selectors = self.selectors(cfg)
        async with pool.page(self.name, headless=cfg.headless) as page:
            await self._open(page, cfg)
            state, _ = await self._resolve_page(
                page, selectors, min(cfg.page_timeout_ms, 25_000)
            )
            if state == "login":
                return False
            if state == "input":
                return True
            raise ProviderUnavailable(
                f"{self.display_name} 登录状态无法判断，页面可能未正确加载"
                f"（当前地址 {page.url}）"
            )
