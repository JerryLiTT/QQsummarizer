from __future__ import annotations

from app.core.config import Settings


def test_microsoft_scopes_accept_space_separated_env(monkeypatch):
    monkeypatch.setenv("QQS_MICROSOFT_SCOPES", "Mail.Send offline_access User.Read")
    settings = Settings(_env_file=None)
    assert settings.microsoft_scopes == ["Mail.Send", "offline_access", "User.Read"]


def test_microsoft_scopes_accept_comma_separated_env(monkeypatch):
    monkeypatch.setenv("QQS_MICROSOFT_SCOPES", "Mail.Send, User.Read")
    settings = Settings(_env_file=None)
    assert settings.microsoft_scopes == ["Mail.Send", "User.Read"]
