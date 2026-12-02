from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class NapCatError(Exception):
    def __init__(self, message: str, *, retcode: int | None = None) -> None:
        super().__init__(message)
        self.retcode = retcode


class NapCatClient:
    def __init__(self, base_url: str, access_token: str | None = None) -> None:
        headers = {"Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(30.0, connect=5.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(
        self, action: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0
    ) -> Any:
        try:
            response = await self._client.post(f"/{action}", json=payload or {}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise NapCatError(f"NapCat 请求失败: {type(exc).__name__}") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise NapCatError(f"NapCat 返回非 JSON（HTTP {response.status_code}）") from exc
        status = str(data.get("status") or "")
        retcode = data.get("retcode")
        if response.status_code >= 400 or status == "failed" or retcode not in (0, None):
            wording = str(data.get("wording") or data.get("message") or "")
            raise NapCatError(
                f"NapCat 接口 {action} 失败（HTTP {response.status_code}, retcode={retcode}）"
                + (f": {wording}" if wording else ""),
                retcode=retcode if isinstance(retcode, int) else None,
            )
        return data.get("data")

    async def get_login_info(self) -> dict[str, Any]:
        data = await self._call("get_login_info", timeout=8.0)
        return data if isinstance(data, dict) else {}

    async def get_group_list(self) -> list[dict[str, Any]]:
        data = await self._call("get_group_list", timeout=20.0)
        return data if isinstance(data, list) else []

    async def send_private_msg(self, user_id: str, message: str) -> str:
        data = await self._call(
            "send_private_msg",
            {"user_id": int(user_id), "message": message},
            timeout=30.0,
        )
        if isinstance(data, dict):
            return str(data.get("message_id") or "")
        return ""

    async def get_msg(self, message_id: str) -> dict[str, Any] | None:
        try:
            data = await self._call("get_msg", {"message_id": int(message_id)})
        except (NapCatError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def get_image(self, file: str) -> dict[str, Any] | None:
        try:
            data = await self._call("get_image", {"file": file})
        except NapCatError:
            return None
        return data if isinstance(data, dict) else None

    async def get_file(self, file_id: str) -> dict[str, Any] | None:
        try:
            data = await self._call("get_file", {"file_id": file_id})
        except NapCatError:
            return None
        return data if isinstance(data, dict) else None

    async def get_group_msg_history(
        self,
        group_id: str,
        *,
        message_seq: str | None = None,
        count: int = 100,
        reverse_order: bool = True,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"group_id": int(group_id), "count": int(count)}
        if message_seq:
            payload["message_seq"] = str(message_seq)
            payload["reverse_order"] = bool(reverse_order)
        data = await self._call("get_group_msg_history", payload, timeout=45.0)
        if isinstance(data, dict):
            messages = data.get("messages")
            if isinstance(messages, list):
                return [item for item in messages if isinstance(item, dict)]
        return []

    async def get_group_file_url(
        self, group_id: str, file_id: str, busid: int | None = None
    ) -> str:
        payload: dict[str, Any] = {"group_id": int(group_id), "file_id": file_id}
        if busid is not None:
            payload["busid"] = busid
        data = await self._call("get_group_file_url", payload)
        if isinstance(data, dict):
            return str(data.get("url") or "")
        return ""
