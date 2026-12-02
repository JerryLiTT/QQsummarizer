from __future__ import annotations

import json
from pathlib import Path

import httpx
import msal
import pytest

from app.core.config import Settings
from app.core.exceptions import (
    AuthExpired,
    ConfigurationError,
    PermanentSendFailure,
    SendFailed,
    UncertainDelivery,
)
from app.database.repositories import emails as email_repo
from app.senders.email.graph_client import GraphClient
from app.senders.email.oauth_manager import OAuthManager
from app.senders.email.token_store import TokenStore


def _client(handler) -> GraphClient:
    return GraphClient(
        httpx.AsyncClient(
            base_url="https://graph.microsoft.com/v1.0",
            transport=httpx.MockTransport(handler),
        )
    )


async def test_send_mail_builds_graph_payload_and_accepts_202():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(202)

    client = _client(handler)
    await client.send_mail(
        "token-abc",
        subject="主题",
        body_html="<p>正文</p>",
        to=["a@example.com"],
        cc=["b@example.com"],
        bcc=["c@example.com"],
        reply_to="r@example.com",
    )
    await client.close()

    assert len(captured) == 1
    request = captured[0]
    assert request.url.path == "/v1.0/me/sendMail"
    assert request.headers["authorization"] == "Bearer token-abc"
    payload = json.loads(request.content)
    message = payload["message"]
    assert message["subject"] == "主题"
    assert message["body"] == {"contentType": "HTML", "content": "<p>正文</p>"}
    assert message["toRecipients"] == [{"emailAddress": {"address": "a@example.com"}}]
    assert message["ccRecipients"] == [{"emailAddress": {"address": "b@example.com"}}]
    assert message["bccRecipients"] == [{"emailAddress": {"address": "c@example.com"}}]
    assert message["replyTo"] == [{"emailAddress": {"address": "r@example.com"}}]
    assert payload["saveToSentItems"] is True


async def test_send_mail_401_means_reauth():
    client = _client(lambda request: httpx.Response(401))
    with pytest.raises(AuthExpired):
        await client.send_mail("t", subject="s", body_html="b", to=["a@example.com"])
    await client.close()


async def test_send_mail_429_surfaces_retry_after():
    client = _client(
        lambda request: httpx.Response(429, headers={"retry-after": "45"})
    )
    with pytest.raises(SendFailed) as error:
        await client.send_mail("t", subject="s", body_html="b", to=["a@example.com"])
    assert error.value.retry_after == 45.0
    await client.close()


async def test_send_mail_5xx_is_retryable():
    client = _client(lambda request: httpx.Response(503))
    with pytest.raises(SendFailed) as error:
        await client.send_mail("t", subject="s", body_html="b", to=["a@example.com"])
    assert not isinstance(error.value, PermanentSendFailure)
    assert "503" in str(error.value)
    await client.close()


async def test_send_mail_4xx_is_permanent_with_safe_detail():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"code": "ErrorInvalidRecipients", "message": "Bad recipient"}},
        )

    client = _client(handler)
    with pytest.raises(PermanentSendFailure) as error:
        await client.send_mail("t", subject="s", body_html="b", to=["bad@example.com"])
    assert "ErrorInvalidRecipients" in str(error.value)
    assert "Bad recipient" in str(error.value)
    await client.close()


async def test_send_mail_connect_error_is_uncertain():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    client = _client(handler)
    with pytest.raises(UncertainDelivery):
        await client.send_mail("t", subject="s", body_html="b", to=["a@example.com"])
    await client.close()


async def test_get_me_success_and_auth_expiry():
    client = _client(
        lambda request: httpx.Response(
            200, json={"mail": "me@example.com", "displayName": "Me"}
        )
    )
    me = await client.get_me("token")
    await client.close()
    assert me["mail"] == "me@example.com"

    client = _client(lambda request: httpx.Response(401))
    with pytest.raises(AuthExpired):
        await client.get_me("token")
    await client.close()


def _cache_with_token() -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    cache.add(
        {
            "client_id": "client-id",
            "scope": ["Mail.Send"],
            "token_endpoint": "https://login.microsoftonline.com/token",
            "response": {
                "token_type": "Bearer",
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "expires_in": 3600,
                "scope": ["Mail.Send"],
            },
        }
    )
    return cache


def test_token_store_roundtrip_and_clear(tmp_path: Path):
    path = tmp_path / "microsoft" / "token_cache.dat"
    store = TokenStore(path)
    cache = _cache_with_token()
    assert cache.has_state_changed is True
    store.save(cache)
    assert path.exists()
    assert "access-token" in path.read_text(encoding="utf-8")

    loaded = store.load()
    assert loaded.has_state_changed is False
    assert "access-token" in loaded.serialize()

    store.clear()
    assert not path.exists()


def test_token_store_survives_corrupt_cache_file(tmp_path: Path):
    path = tmp_path / "microsoft" / "token_cache.dat"
    path.parent.mkdir(parents=True)
    path.write_text("not-json", encoding="utf-8")
    loaded = TokenStore(path).load()
    assert loaded.serialize().startswith("{")


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "storage",
        log_dir=tmp_path / "logs",
        microsoft_client_id="client-id",
    )


def test_oauth_without_account_marks_needs_reauth(db, tmp_path):
    class EmptyApp:
        def get_accounts(self):
            return []

    manager = OAuthManager(db, _settings(tmp_path), _client(lambda r: httpx.Response(200)))
    manager._app = lambda: EmptyApp()  # type: ignore[method-assign]

    with pytest.raises(AuthExpired):
        manager.get_token_sync()

    with db.session() as session:
        account = email_repo.get_account(session)
    assert account is not None
    assert account.oauth_status == "needs_reauth"
    assert "尚未连接" in account.last_error


async def test_oauth_verify_true_and_false(db, tmp_path):
    from tests.support import add_email_account

    add_email_account(db, email_address="me@example.com")

    class TokenApp:
        def get_accounts(self):
            return [{"username": "me@example.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "fresh-token"}

    manager = OAuthManager(
        db,
        _settings(tmp_path),
        _client(lambda r: httpx.Response(200, json={"mail": "me@example.com"})),
    )
    manager._app = lambda: TokenApp()  # type: ignore[method-assign]

    assert await manager.verify() is True
    with db.session() as session:
        assert email_repo.get_account(session).oauth_status == "connected"

    manager._graph = _client(lambda r: httpx.Response(401))
    assert await manager.verify() is False


async def test_oauth_finalize_connection_records_account(db, tmp_path):
    graph = _client(
        lambda r: httpx.Response(
            200, json={"mail": "sender@outlook.com", "displayName": "Sender"}
        )
    )
    settings = _settings(tmp_path)
    manager = OAuthManager(db, settings, graph)

    result = await manager.finalize_connection("token")

    assert result == {"email_address": "sender@outlook.com", "display_name": "Sender"}
    with db.session() as session:
        account = email_repo.get_account(session)
    assert account.email_address == "sender@outlook.com"
    assert account.oauth_status == "connected"
    assert account.token_cache_path == str(settings.token_cache_path)


def test_oauth_disconnect_clears_cache_and_account(db, tmp_path):
    settings = _settings(tmp_path)
    settings.ensure_directories()
    store = TokenStore(settings.token_cache_path)
    store.save(_cache_with_token())
    assert settings.token_cache_path.exists()

    manager = OAuthManager(db, settings, _client(lambda r: httpx.Response(200)))
    manager.disconnect()

    assert not settings.token_cache_path.exists()
    with db.session() as session:
        account = email_repo.get_account(session)
    assert account.oauth_status == "not_connected"
    assert account.email_address == ""


def test_oauth_without_client_id_is_configuration_error(db, tmp_path):
    settings = Settings(data_dir=tmp_path / "storage", log_dir=tmp_path / "logs")
    manager = OAuthManager(db, settings, _client(lambda r: httpx.Response(200)))
    with pytest.raises(ConfigurationError):
        manager.get_token_sync()
    assert manager.token_status() == "not_configured"
