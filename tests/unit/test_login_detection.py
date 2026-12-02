from __future__ import annotations

from app.ai.base import ProviderConfig
from app.ai.login_detector import any_visible, login_required, wait_for_any
from app.ai.providers.doubao_web import DoubaoWebProvider


class FakeHandle:
    def __init__(self, visible: bool) -> None:
        self.visible = visible

    async def is_visible(self) -> bool:
        return self.visible


class FakeLocator:
    def __init__(self, handles: list[FakeHandle]) -> None:
        self._handles = handles

    async def count(self) -> int:
        return len(self._handles)

    def nth(self, index: int) -> FakeHandle:
        return self._handles[index]


class FakePage:
    def __init__(self, mapping: dict[str, list[bool]], url: str = "https://example.com/") -> None:
        self._mapping = mapping
        self.url = url

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator([FakeHandle(item) for item in self._mapping.get(selector, [])])


async def test_any_visible_checks_past_hidden_prerendered_copies() -> None:
    page = FakePage({"text=扫码登录": [False, True]})
    assert await any_visible(page, ["text=扫码登录"]) is True


async def test_wait_for_any_returns_a_visible_match() -> None:
    page = FakePage({"textarea": [False, False, True]})
    handle = await wait_for_any(page, ["textarea"], timeout_ms=500, poll_seconds=0.05)
    assert handle is not None
    assert await handle.is_visible() is True


async def test_wait_for_any_returns_none_when_nothing_visible() -> None:
    page = FakePage({"textarea": [False]})
    assert await wait_for_any(page, ["textarea"], timeout_ms=200, poll_seconds=0.05) is None


async def test_login_required_detects_redirect_url() -> None:
    page = FakePage({}, url="https://chat.deepseek.com/sign_in")
    assert await login_required(page, [], ["sign_in"]) is True


async def test_doubao_stays_logged_out_when_header_login_button_is_visible() -> None:
    provider = DoubaoWebProvider()
    cfg = ProviderConfig(url="https://www.doubao.com/chat/")
    page = FakePage(
        {
            "button:has-text('登录')": [True],
            "div[contenteditable='true']": [True],
        }
    )
    assert await provider.page_logged_in(page, cfg) is False

    page = FakePage(
        {
            "button:has-text('登录')": [False],
            "div[contenteditable='true']": [True],
        }
    )
    assert await provider.page_logged_in(page, cfg) is True
