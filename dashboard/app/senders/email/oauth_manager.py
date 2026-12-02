from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import msal

from app.core.config import Settings
from app.core.exceptions import AuthExpired, ConfigurationError
from app.core.timezone import now_utc
from app.database.database import Database
from app.database.repositories import emails as email_repo
from app.senders.email.graph_client import GraphClient
from app.senders.email.token_store import TokenStore

logger = logging.getLogger(__name__)


class OAuthManager:
    """Microsoft personal-account public client flow with an on-disk token cache."""

    def __init__(self, db: Database, settings: Settings, graph: GraphClient) -> None:
        self._db = db
        self._settings = settings
        self._graph = graph
        self._store = TokenStore(settings.token_cache_path)
        self._cache: msal.SerializableTokenCache | None = None
        self._lock = threading.Lock()

    def _app(self) -> msal.PublicClientApplication:
        if not self._settings.microsoft_client_id:
            raise ConfigurationError(
                "未配置 QQS_MICROSOFT_CLIENT_ID，无法连接 Outlook"
            )
        with self._lock:
            if self._cache is None:
                self._cache = self._store.load()
            return msal.PublicClientApplication(
                self._settings.microsoft_client_id,
                authority=self._settings.microsoft_authority,
                token_cache=self._cache,
                timeout=10,
            )

    def acquire_interactive(self) -> str:
        """Blocking interactive authorization; run in a worker thread."""
        app = self._app()
        result = app.acquire_token_interactive(
            scopes=self._settings.microsoft_scopes,
            redirect_uri=self._settings.microsoft_redirect_uri,
            prompt="select_account",
        )
        if not isinstance(result, dict) or "access_token" not in result:
            description = str(
                result.get("error_description") or result.get("error") or "授权失败"
            )
            raise ConfigurationError(f"Outlook 授权失败：{description[:300]}")
        if self._cache is not None:
            self._store.save(self._cache)
        return str(result["access_token"])

    async def finalize_connection(self, access_token: str) -> dict[str, Any]:
        me = await self._graph.get_me(access_token)
        email = str(me.get("mail") or me.get("userPrincipalName") or "")
        display = str(me.get("displayName") or "")
        with self._db.session() as session:
            account = email_repo.ensure_account(session)
            account.provider = "microsoft_graph"
            account.email_address = email
            if display:
                account.display_name = display
            account.oauth_status = "connected"
            account.token_cache_path = str(self._settings.token_cache_path)
            account.last_authorized_at = now_utc()
            account.last_refresh_at = now_utc()
            account.last_error = ""
        return {"email_address": email, "display_name": display}

    def token_status(self) -> str:
        try:
            app = self._app()
        except ConfigurationError:
            return "not_configured"
        accounts = app.get_accounts()
        with self._db.session() as session:
            account = email_repo.get_account(session)
            stored = account.oauth_status if account else "not_connected"
        if not accounts:
            return "not_connected"
        if stored == "needs_reauth":
            return "needs_reauth"
        return "connected"

    def get_token_sync(self) -> str:
        app = self._app()
        accounts = app.get_accounts()
        if not accounts:
            self._mark_needs_reauth("尚未连接 Outlook")
            raise AuthExpired("尚未连接 Outlook，请先完成授权")
        result = app.acquire_token_silent(
            scopes=self._settings.microsoft_scopes, account=accounts[0]
        )
        if not isinstance(result, dict) or "access_token" not in result:
            error = ""
            if isinstance(result, dict):
                error = str(result.get("error_description") or result.get("error") or "")
            self._mark_needs_reauth(error or "无法静默刷新 Token")
            raise AuthExpired("Outlook 授权已失效，需要重新授权")
        if self._cache is not None:
            self._store.save(self._cache)
        with self._db.session() as session:
            account = email_repo.get_account(session)
            if account is not None:
                account.oauth_status = "connected"
                account.last_refresh_at = now_utc()
                account.last_error = ""
        return str(result["access_token"])

    async def get_token(self) -> str:
        return await asyncio.to_thread(self.get_token_sync)

    def _mark_needs_reauth(self, error: str) -> None:
        with self._db.session() as session:
            account = email_repo.ensure_account(session)
            account.oauth_status = "needs_reauth"
            account.last_error = error[:1000]

    def mark_needs_reauth(self, error: str) -> None:
        self._mark_needs_reauth(error)

    def disconnect(self) -> None:
        self._store.clear()
        with self._lock:
            self._cache = None
        with self._db.session() as session:
            account = email_repo.ensure_account(session)
            account.oauth_status = "not_connected"
            account.email_address = ""
            account.last_authorized_at = None
            account.last_refresh_at = None
            account.last_error = ""

    async def verify(self) -> bool:
        try:
            token = await self.get_token()
        except (AuthExpired, ConfigurationError):
            return False
        try:
            await self._graph.get_me(token)
            return True
        except Exception:
            logger.warning("验证 Outlook 授权失败", exc_info=True)
            return False
