from __future__ import annotations

from app.ai.providers.web_base import GenericWebProvider


class DeepSeekWebProvider(GenericWebProvider):
    name = "deepseek"
    display_name = "DeepSeek"
    DEFAULT_INPUTS = [
        "textarea#chat-input",
        "textarea[placeholder]",
        "textarea",
        "div[contenteditable='true']",
        "div[role='textbox']",
        "[contenteditable='plaintext-only']",
    ]
    DEFAULT_ASSISTANTS = [".ds-markdown", "div.ds-markdown", "[class*='markdown']"]
    DEFAULT_STOPS = [
        "div[role='button']:has-text('停止生成')",
        "button:has-text('停止生成')",
        "div[role='button']:has-text('停止')",
        "button:has-text('停止')",
    ]
    DEFAULT_LOGIN = [
        "text=扫码登录",
        "text=微信扫码登录",
        "text=手机号登录",
        "text=密码登录",
        "text=发送验证码",
        "text=登录 / 注册",
        "text=登录/注册",
        "button:has-text('登录')",
        "text=Sign in",
    ]
    # chat.deepseek.com redirects logged-out visitors to /sign_in.
    DEFAULT_LOGIN_URLS = ["sign_in", "signin", "/login"]
