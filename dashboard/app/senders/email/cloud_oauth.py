from __future__ import annotations

import asyncio
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from uuid import UUID

from app.core.exceptions import ConfigurationError
from app.database.repositories import emails as email_repo
from app.senders.email.oauth_manager import OAuthManager


class CloudOAuth(OAuthManager):
    def __init__(self, db, settings, graph):
        self._client_id_file = settings.microsoft_dir / "client-id"
        client_id = settings.microsoft_client_id
        if self._client_id_file.is_file():
            client_id = self._client_id_file.read_text(encoding="utf-8").strip()
        options = settings.model_copy(update={
            "microsoft_client_id": client_id,
            "microsoft_scopes": [
                scope for scope in settings.microsoft_scopes
                if scope.lower() not in {"openid", "profile", "offline_access"}
            ],
        })
        super().__init__(db, options, graph)
        self._device_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._flow: dict | None = None
        self._display: dict | None = None
        self._owner: int | None = None

    @property
    def client_id(self) -> str:
        return self._settings.microsoft_client_id or ""

    def configure(self, value: str) -> None:
        try:
            client_id = str(UUID(value))
        except ValueError:
            raise ConfigurationError("应用 ID 应为 Microsoft Entra 的客户端 ID") from None
        if client_id == self.client_id:
            return
        if self._device_lock.locked() or (self._task is not None and not self._task.done()):
            raise ConfigurationError("Outlook 正在授权，请完成授权或先断开连接")
        if self._settings.token_cache_path.exists():
            raise ConfigurationError("请先断开当前 Outlook 授权，再更换应用 ID")
        temporary = NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self._client_id_file.parent, delete=False,
        )
        try:
            with temporary:
                temporary.write(client_id + "\n")
            os.replace(temporary.name, self._client_id_file)
        finally:
            Path(temporary.name).unlink(missing_ok=True)
        with self._lock:
            self._cache = None
            self._settings.microsoft_client_id = client_id

    def token_status(self) -> str:
        if not self.client_id:
            return "not_configured"
        with self._db.session() as session:
            account = email_repo.get_account(session)
            status = account.oauth_status if account else "not_connected"
        if status == "connected" and not self._settings.token_cache_path.exists():
            return "not_connected"
        return status

    def display(self, owner: int) -> dict | None:
        return self._display if owner == self._owner else None

    async def begin_device(self, owner: int) -> None:
        async with self._device_lock:
            if self._task is not None and not self._task.done():
                if owner != self._owner:
                    raise ConfigurationError("另一个管理员正在授权 Outlook")
                return
            try:
                client = await asyncio.to_thread(self._app)
                flow = await asyncio.to_thread(
                    client.initiate_device_flow, scopes=self._settings.microsoft_scopes,
                )
            except ConfigurationError:
                raise
            except Exception:
                raise ConfigurationError("无法连接 Microsoft 授权服务") from None
            if not flow.get("device_code") or not flow.get("user_code"):
                raise ConfigurationError("Microsoft 未签发设备验证码，请检查应用是否允许公共客户端")
            uri = str(flow.get("verification_uri") or "")
            target = urlsplit(uri)
            if target.scheme != "https" or target.netloc not in {
                "microsoft.com", "www.microsoft.com", "login.microsoftonline.com",
            }:
                uri = "https://www.microsoft.com/devicelogin"
            self._owner, self._flow = owner, flow
            self._display = {"uri": uri, "code": str(flow["user_code"])}
            self._task = asyncio.create_task(self._complete_device(client, flow), name="outlook-device-flow")

    async def _complete_device(self, client, flow: dict) -> None:
        try:
            result = await asyncio.to_thread(client.acquire_token_by_device_flow, flow)
            if not result.get("access_token"):
                self._display = {"error": "Outlook 授权未完成，请重新连接"}
                return
            await self.finalize_connection(str(result["access_token"]))
            if self._cache is not None:
                self._store.save(self._cache)
            self._display = None
        except asyncio.CancelledError:
            raise
        except Exception:
            self._display = {"error": "Outlook 授权失败，请重新连接"}
        finally:
            self._flow = None

    def close(self) -> None:
        if self._flow is not None:
            self._flow["expires_at"] = 0
        if self._task is not None:
            self._task.cancel()
        self._display = None

    def disconnect(self) -> None:
        self.close()
        super().disconnect()
