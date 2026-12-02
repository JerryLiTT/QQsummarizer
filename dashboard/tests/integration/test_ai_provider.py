from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.ai.provider_manager import ProviderManager
from app.core.exceptions import ProviderError, ProviderLoginRequired
from app.services.config_service import ConfigService
from tests.support import FakeWebProvider, RecordingNotifier


def _manager(db, notifier=None) -> ProviderManager:
    with db.session() as session:
        ConfigService(session).update(
            {"deepseek_max_retries": 0, "doubao_max_retries": 0}
        )
    pool = SimpleNamespace(started=True, unavailable_reason="")
    manager = ProviderManager(db, pool, notifier=notifier)
    return manager


def _swap(manager, deepseek: FakeWebProvider, doubao: FakeWebProvider) -> None:
    manager._providers = {"deepseek": deepseek, "doubao": doubao}


async def test_prefers_deepseek_when_available(db):
    manager = _manager(db)
    deepseek = FakeWebProvider("deepseek", "DeepSeek", result="deepseek 回答")
    doubao = FakeWebProvider("doubao", "豆包", result="doubao 回答")
    _swap(manager, deepseek, doubao)

    result = await manager.complete("你好")

    assert result.text == "deepseek 回答"
    assert result.provider == "deepseek"
    assert manager.states["deepseek"].status == "ok"
    assert manager.states["deepseek"].last_success_at is not None
    assert doubao.calls == []


async def test_falls_back_to_doubao_when_deepseek_errors(db):
    manager = _manager(db)
    deepseek = FakeWebProvider(
        "deepseek", "DeepSeek", error=ProviderError("页面超时")
    )
    doubao = FakeWebProvider("doubao", "豆包", result="备用回答")
    _swap(manager, deepseek, doubao)

    result = await manager.complete("你好")

    assert result.provider == "doubao"
    assert result.text == "备用回答"
    assert len(deepseek.calls) == 1
    assert len(doubao.calls) == 1
    assert manager.states["deepseek"].status == "error"
    assert "页面超时" in manager.states["deepseek"].last_error
    assert manager.states["doubao"].status == "ok"


async def test_preferred_provider_is_tried_first(db):
    manager = _manager(db)
    deepseek = FakeWebProvider("deepseek", "DeepSeek", result="ds")
    doubao = FakeWebProvider("doubao", "豆包", result="db")
    _swap(manager, deepseek, doubao)

    result = await manager.complete("你好", preferred="doubao")

    assert result.provider == "doubao"
    assert deepseek.calls == []


async def test_all_providers_failing_raises_and_notifies(db):
    manager = _manager(db)
    notifier = RecordingNotifier()
    manager.set_notifier(notifier)
    deepseek = FakeWebProvider("deepseek", "DeepSeek", error=ProviderError("A失败"))
    doubao = FakeWebProvider("doubao", "豆包", error=ProviderError("B失败"))
    _swap(manager, deepseek, doubao)

    with pytest.raises(ProviderError) as error:
        await manager.complete("你好")
    assert "所有 AI Provider 均失败" in str(error.value)
    assert "DeepSeek" in str(error.value) and "豆包" in str(error.value)
    assert len(notifier.messages) == 1
    assert "AI总结失败" in notifier.messages[0]

    # The same failure notification is rate-limited.
    with pytest.raises(ProviderError):
        await manager.complete("你好")
    assert len(notifier.messages) == 1


async def test_login_required_pauses_ai_and_notifies_admin(db):
    manager = _manager(db)
    notifier = RecordingNotifier()
    manager.set_notifier(notifier)
    deepseek = FakeWebProvider(
        "deepseek", "DeepSeek", error=ProviderLoginRequired("需要扫码登录")
    )
    doubao = FakeWebProvider("doubao", "豆包", result="不应使用")
    _swap(manager, deepseek, doubao)

    with pytest.raises(ProviderLoginRequired):
        await manager.complete("你好")

    assert manager.paused is True
    assert "DeepSeek" in manager.paused_reason
    assert manager.states["deepseek"].status == "needs_login"
    assert len(notifier.messages) == 1
    assert "AI服务异常" in notifier.messages[0]
    assert doubao.calls == []

    with pytest.raises(ProviderLoginRequired):
        await manager.complete("再次请求")
    assert len(deepseek.calls) == 1
    assert len(notifier.messages) == 1

    manager.resume()
    assert manager.paused is False
    assert manager.states["deepseek"].status == "unknown"


async def test_check_login_updates_state_and_resumes(db):
    manager = _manager(db)

    class FailingProvider(FakeWebProvider):
        async def check_login(self, cfg, pool):
            return False

    _swap(
        manager,
        FailingProvider("deepseek", "DeepSeek"),
        FakeWebProvider("doubao", "豆包"),
    )
    assert await manager.check_login("deepseek") is False
    assert manager.states["deepseek"].status == "needs_login"

    manager.resume()
    manager.states["deepseek"].status = "needs_login"
    assert await manager.check_login("doubao") is True
    assert manager.states["doubao"].status == "ok"
    assert manager.paused is False

    with pytest.raises(ValueError):
        await manager.check_login("unknown")


async def test_login_watcher_closes_window_and_resumes(db, monkeypatch):
    manager = _manager(db)

    class WatchingProvider(FakeWebProvider):
        async def page_logged_in(self, page, cfg):
            return True

    class FakePage:
        def is_closed(self):
            return False

    class FakePool:
        started = True
        unavailable_reason = ""
        closed = False

        async def active_login_page(self, name):
            return fake_page

        async def close_manual_login(self, name):
            FakePool.closed = True

    deepseek = WatchingProvider("deepseek", "DeepSeek")
    _swap(manager, deepseek, FakeWebProvider("doubao", "豆包"))
    manager._pool = FakePool()
    fake_page = FakePage()
    manager._pause("DeepSeek需要重新登录")

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr("app.ai.provider_manager.asyncio.sleep", fast_sleep)
    cfg = manager._snapshot("deepseek")[0]
    manager._watch_login("deepseek", cfg, fake_page)
    task = manager._login_watchers["deepseek"]
    await task

    assert FakePool.closed is True
    assert manager.paused is False
    assert manager.states["deepseek"].status == "ok"
    assert "deepseek" not in manager._login_watchers


async def test_closed_browser_is_reset_and_reported(db):
    manager = _manager(db)

    class TargetClosedError(Exception):
        pass

    class RecordingPool:
        started = True
        unavailable_reason = ""

        def __init__(self) -> None:
            self.reset_calls: list[str] = []

        async def reset(self, name: str) -> None:
            self.reset_calls.append(name)

    pool = RecordingPool()
    manager._pool = pool
    _swap(
        manager,
        FakeWebProvider("deepseek", "DeepSeek", error=TargetClosedError("boom")),
        FakeWebProvider("doubao", "豆包", error=ProviderError("B失败")),
    )

    with pytest.raises(ProviderError) as error:
        await manager.complete("你好")

    assert "浏览器进程已关闭" in str(error.value)
    assert pool.reset_calls == ["deepseek"]


async def test_fallback_login_issue_does_not_pause_when_primary_ok(db):
    manager = _manager(db)

    class FailLogin(FakeWebProvider):
        async def check_login(self, cfg, pool):
            return False

    _swap(
        manager,
        FakeWebProvider("deepseek", "DeepSeek"),
        FailLogin("doubao", "豆包"),
    )
    manager.states["deepseek"].status = "ok"

    assert await manager.check_login("doubao") is False
    assert manager.states["doubao"].status == "needs_login"
    assert manager.paused is False


async def test_check_login_pauses_only_when_all_providers_need_login(db):
    manager = _manager(db)

    class FailLogin(FakeWebProvider):
        async def check_login(self, cfg, pool):
            return False

    _swap(
        manager,
        FakeWebProvider("deepseek", "DeepSeek"),
        FailLogin("doubao", "豆包"),
    )
    manager.states["deepseek"].status = "needs_login"

    assert await manager.check_login("doubao") is False
    assert manager.paused is True


def test_status_reports_provider_state(db):
    manager = _manager(db)
    _swap(
        manager,
        FakeWebProvider("deepseek", "DeepSeek"),
        FakeWebProvider("doubao", "豆包"),
    )
    manager._pause("需要登录")
    status = manager.status()
    assert status["paused"] is True
    assert status["paused_reason"] == "需要登录"
    assert status["browser_available"] is True
    assert status["providers"]["deepseek"]["display_name"] == "DeepSeek"
    assert status["providers"]["doubao"]["display_name"] == "豆包"
