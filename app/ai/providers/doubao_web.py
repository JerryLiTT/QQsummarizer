from __future__ import annotations

from app.ai.providers.web_base import GenericWebProvider


class DoubaoWebProvider(GenericWebProvider):
    name = "doubao"
    display_name = "豆包"
    DEFAULT_INPUTS = [
        "div[contenteditable='true']",
        "div[role='textbox']",
        "textarea",
        "[contenteditable='plaintext-only']",
    ]
    DEFAULT_ASSISTANTS = [
        "[data-testid='message_text_content']",
        ".flow-markdown-body",
        "[class*='message-content']",
        ".markdown",
    ]
    DEFAULT_STOPS = [
        "button:has-text('停止生成')",
        "button:has-text('停止')",
        "div[role='button']:has-text('停止')",
    ]
    # Doubao keeps the composer visible while logged out, so the header
    # "登录" button is the reliable signal; check it before typing.
    DEFAULT_LOGIN = [
        "button:has-text('登录')",
        "text=扫码登录",
        "text=验证码登录",
        "text=手机号登录",
        "text=登录 / 注册",
        "text=登录/注册",
        "text=Sign in",
    ]
