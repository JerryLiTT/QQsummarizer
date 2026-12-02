from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from app.ai.base import AIResult, ProviderConfig, ProviderState
from app.ai.browser_pool import BrowserPool
from app.ai.providers.deepseek_web import DeepSeekWebProvider
from app.ai.providers.doubao_web import DoubaoWebProvider
from app.ai.retry_policy import RetryPolicy, run_with_retries
from app.core.exceptions import (
    ProviderError,
    ProviderLoginRequired,
    ProviderUnavailable,
)
from app.core.timezone import now_utc
from app.database.database import Database
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]


class ProviderManager:
    def __init__(
        self,
        db: Database,
        pool: BrowserPool,
        *,
        notifier: Notifier | None = None,
    ) -> None:
        self._db = db
        self._pool = pool
        self._notifier = notifier
        self._providers = {
            "deepseek": DeepSeekWebProvider(),
            "doubao": DoubaoWebProvider(),
        }
        self.states: dict[str, ProviderState] = {
            "deepseek": ProviderState(),
            "doubao": ProviderState(),
        }
        self.paused_reason = ""
        self._notify_last: dict[str, float] = {}
        self._login_watchers: dict[str, asyncio.Task[None]] = {}

    @property
    def paused(self) -> bool:
        return bool(self.paused_reason)

    @property
    def browser_available(self) -> bool:
        return self._pool.started

    def set_notifier(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def _snapshot(self, provider: str) -> tuple[ProviderConfig, RetryPolicy]:
        with self._db.session() as session:
            config = ConfigService(session)
            if provider == "deepseek":
                url = config.get_str("deepseek_url")
                selectors = config.get("deepseek_selectors") or {}
                retries = config.get_int("deepseek_max_retries")
            else:
                url = config.get_str("doubao_url")
                selectors = config.get("doubao_selectors") or {}
                retries = config.get_int("doubao_max_retries")
            cfg = ProviderConfig(
                url=url,
                selectors=dict(selectors) if isinstance(selectors, dict) else {},
                page_timeout_ms=config.get_int("ai_page_timeout_seconds") * 1000,
                reply_timeout_ms=config.get_int("ai_reply_timeout_seconds") * 1000,
                stable_seconds=config.get_float("ai_reply_stable_seconds"),
                headless=config.get_bool("ai_headless"),
            )
            policy = RetryPolicy(max_retries=retries)
        return cfg, policy

    async def _notify(self, text: str, key: str, cooldown_seconds: int = 600) -> None:
        if self._notifier is None:
            return
        now = time.time()
        if now - self._notify_last.get(key, 0) < cooldown_seconds:
            return
        self._notify_last[key] = now
        try:
            await self._notifier(text)
        except Exception:
            logger.warning("管理员通知发送失败", exc_info=True)

    def _pause(self, reason: str) -> None:
        self.paused_reason = reason
        logger.error("AI 自动任务已暂停: %s", reason)

    def resume(self) -> None:
        self.paused_reason = ""
        for state in self.states.values():
            if state.status == "needs_login":
                state.status = "unknown"

    async def stop(self) -> None:
        for task in list(self._login_watchers.values()):
            task.cancel()
        self._login_watchers.clear()

    async def complete(
        self, prompt: str, *, preferred: str | None = None
    ) -> AIResult:
        if self.paused:
            raise ProviderLoginRequired(self.paused_reason)
        order = ["deepseek", "doubao"]
        if preferred in order:
            order.remove(preferred)
            order.insert(0, preferred)

        errors: list[str] = []
        for provider_name in order:
            provider = self._providers[provider_name]
            cfg, policy = self._snapshot(provider_name)
            state = self.states[provider_name]

            async def attempt() -> str:
                try:
                    return await provider.complete(prompt, cfg, self._pool)
                except Exception as exc:
                    # A crashed/killed Chromium surfaces as TargetClosedError and
                    # is not retryable by itself; rebuild the context so the
                    # retry policy gets a fresh browser.
                    if type(exc).__name__ in {"TargetClosedError", "BrowserClosedError"}:
                        reset = getattr(self._pool, "reset", None)
                        if reset is not None:
                            await reset(provider_name)
                        raise ProviderUnavailable(
                            f"{provider.display_name} 浏览器进程已关闭，已重建浏览器"
                        ) from exc
                    raise

            try:
                started = time.monotonic()
                text = await run_with_retries(
                    attempt,
                    policy,
                    on_retry=lambda n, exc, p=provider_name: logger.warning(
                        "%s 第 %s 次重试，原因: %s", p, n, exc
                    ),
                )
                state.status = "ok"
                state.last_success_at = now_utc()
                state.last_error = ""
                state.last_checked_at = now_utc()
                return AIResult(
                    text=text,
                    provider=provider_name,
                    duration_seconds=time.monotonic() - started,
                )
            except ProviderLoginRequired as exc:
                state.status = "needs_login"
                state.last_error = str(exc)
                state.last_failure_at = now_utc()
                self._pause(
                    f"{provider.display_name}需要重新登录，AI 自动任务已暂停。"
                    f"请在管理面板打开 {provider.display_name} 并手动登录。"
                )
                await self._notify(
                    f"【AI服务异常】\n\n{provider.display_name}需要重新登录。\n"
                    "AI自动任务已暂停。\n请在管理面板重新登录后恢复任务。",
                    key=f"login:{provider_name}",
                )
                raise
            except Exception as exc:
                state.status = "error"
                state.last_error = f"{type(exc).__name__}: {exc}"
                state.last_failure_at = now_utc()
                errors.append(f"{provider.display_name}: {state.last_error}")
                logger.error(
                    "%s 调用失败: %s", provider.display_name, state.last_error
                )

        message = "所有 AI Provider 均失败：" + "；".join(errors)
        await self._notify(
            "【AI总结失败】\n\n" + message,
            key="ai:all_failed",
        )
        raise ProviderError(message)

    async def _mark_needs_login(self, name: str) -> None:
        display = self._providers[name].display_name
        # A logged-out fallback provider must not stop the primary from working;
        # only pause when no other provider is usable.
        others_usable = any(
            state.status in {"ok", "unknown"}
            for other, state in self.states.items()
            if other != name
        )
        await self._notify(
            f"【AI服务异常】\n\n{display}需要重新登录。\n"
            + (
                "已切换到其他可用 Provider 继续工作。\n"
                if others_usable
                else "AI自动任务已暂停。\n"
            )
            + "请在管理面板重新登录后恢复任务。",
            key=f"login:{name}",
        )
        if others_usable:
            logger.warning(
                "%s 需要重新登录；其他 Provider 仍可用，AI 任务继续", display
            )
            return
        self._pause(
            "所有 AI Provider 都需要重新登录，AI 自动任务已暂停。"
            "请在管理面板分别打开登录窗口完成登录。"
        )

    async def check_login(self, provider: str, *, manual: bool = False) -> bool:
        name = provider.lower()
        if name not in self._providers:
            raise ValueError("未知 AI Provider")
        cfg, _ = self._snapshot(name)
        state = self.states[name]
        state.last_checked_at = now_utc()
        state.checked_url = cfg.url
        try:
            if manual:
                page = await self._pool.active_login_page(name)
                if page is not None:
                    provider = self._providers[name]
                    logged_in = await provider.page_logged_in(page, cfg)  # type: ignore[attr-defined]
                    if logged_in:
                        watcher = self._login_watchers.pop(name, None)
                        if watcher is not None:
                            watcher.cancel()
                        await self._pool.close_manual_login(name)
                        state.status = "ok"
                        state.last_error = ""
                        self.resume()
                        return True
                    state.status = "needs_login"
                    state.last_error = "需要重新登录"
                    await self._mark_needs_login(name)
                    return False
            ok = await self._providers[name].check_login(cfg, self._pool)
            state.status = "ok" if ok else "needs_login"
            state.last_error = "" if ok else "需要重新登录"
            if ok:
                self.resume()
            else:
                await self._mark_needs_login(name)
            return ok
        except ProviderLoginRequired:
            state.status = "needs_login"
            state.last_error = "需要重新登录"
            await self._mark_needs_login(name)
            return False
        except Exception as exc:
            state.status = "error"
            state.last_error = f"{type(exc).__name__}: {exc}"
            logger.error("检查 %s 登录状态失败: %s", name, state.last_error)
            return False

    async def open_login(self, provider: str) -> str:
        name = provider.lower()
        if name not in self._providers:
            raise ValueError("未知 AI Provider")
        cfg, _ = self._snapshot(name)
        page = await self._pool.open_manual_login(name, cfg.url)
        self._watch_login(name, cfg, page)
        return cfg.url

    def _watch_login(self, name: str, cfg: ProviderConfig, page: Any) -> None:
        """Close the login window and resume AI as soon as login succeeds.

        The user only has to scan the QR code; no extra "I have logged in"
        click is needed.
        """
        existing = self._login_watchers.pop(name, None)
        if existing is not None:
            existing.cancel()
        self._login_watchers[name] = asyncio.create_task(
            self._await_login(name, cfg, page), name=f"ai-login-watch:{name}"
        )

    async def _await_login(
        self, name: str, cfg: ProviderConfig, page: Any
    ) -> None:
        provider = self._providers[name]
        state = self.states[name]
        display = provider.display_name
        # Several consecutive positives are required: Doubao renders its
        # composer briefly while logged out and only shows the header login
        # button after the page settles.
        confirmed = 0
        try:
            for _ in range(300):
                await asyncio.sleep(2)
                if page.is_closed():
                    return
                if await self._pool.active_login_page(name) is not page:
                    return
                try:
                    logged_in = await provider.page_logged_in(page, cfg)
                except Exception:
                    logged_in = False
                if not logged_in:
                    confirmed = 0
                    continue
                confirmed += 1
                if confirmed < 5:
                    continue
                await self._pool.close_manual_login(name)
                state.status = "ok"
                state.last_error = ""
                self.resume()
                logger.info("%s 登录已确认，AI 自动任务已恢复", display)
                return
        except asyncio.CancelledError:
            raise
        finally:
            self._login_watchers.pop(name, None)

    def status(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "paused": self.paused,
            "paused_reason": self.paused_reason,
            "browser_available": self._pool.started,
            "browser_error": self._pool.unavailable_reason,
            "providers": {},
        }
        for name, state in self.states.items():
            info = asdict(state)
            info["last_success_at"] = (
                state.last_success_at.isoformat() if state.last_success_at else None
            )
            info["last_failure_at"] = (
                state.last_failure_at.isoformat() if state.last_failure_at else None
            )
            info["last_checked_at"] = (
                state.last_checked_at.isoformat() if state.last_checked_at else None
            )
            info["display_name"] = self._providers[name].display_name
            result["providers"][name] = info
        return result
