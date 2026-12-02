from __future__ import annotations

from typing import Any

import httpx


class NapCatError(Exception):
    def __init__(self, message: str, *, retcode: int | None = None) -> None:
        super().__init__(message)
        self.retcode = retcode


class NapCatClient:
    def __init__(
        self, base_url: str, access_token: str | None = None, *, snowluma: bool = False
    ) -> None:
        self.snowluma = snowluma
        headers = {"Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(30.0, connect=5.0),
            trust_env=not snowluma,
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
        if not isinstance(data, dict):
            raise NapCatError("OneBot 返回的数据格式无效")
        if self.snowluma:
            retcode = data.get("retcode")
            safe_code = retcode if type(retcode) is int else None
            if not response.is_success or safe_code != 0 or data.get("status") == "failed":
                raise NapCatError(
                    f"SnowLuma 接口 {action} 失败（HTTP {response.status_code}, retcode={safe_code}）",
                    retcode=safe_code,
                )
            return data.get("data")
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

    async def get_status(self) -> dict[str, Any]:
        data = await self._call("get_status", timeout=8.0)
        return data if isinstance(data, dict) else {}

    async def get_login_info(self) -> dict[str, Any]:
        data = await self._call("get_login_info", timeout=8.0)
        return data if isinstance(data, dict) else {}

    async def get_group_list(self) -> list[dict[str, Any]]:
        data = await self._call("get_group_list", timeout=20.0)
        return data if isinstance(data, list) else []

    async def send_private_msg(self, user_id: str, message: str) -> str:
        payload: dict[str, Any] = {"user_id": int(user_id), "message": message}
        if self.snowluma:
            payload["auto_escape"] = True
        data = await self._call("send_private_msg", payload, timeout=30.0)
        if isinstance(data, dict):
            return str(data.get("message_id") or "")
        return ""

    async def get_msg(self, message_id: str) -> dict[str, Any] | None:
        try:
            identifier: int | str = int(message_id)
        except ValueError:
            if not self.snowluma:
                return None
            identifier = message_id
        try:
            data = await self._call("get_msg", {"message_id": identifier})
        except NapCatError:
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
        message_id: int | str | None = None,
        count: int = 100,
        reverse_order: bool = True,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"group_id": int(group_id), "count": int(count)}
        if self.snowluma:
            if message_id is not None:
                payload["message_id"] = message_id
        elif message_seq:
            payload["message_seq"] = str(message_seq)
            payload["reverse_order"] = bool(reverse_order)
        data = await self._call("get_group_msg_history", payload, timeout=45.0)
        messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            if self.snowluma:
                raise NapCatError("SnowLuma 历史返回缺少消息列表")
            return []
        if self.snowluma:
            return [_snowluma_history_event(item, group_id) for item in messages]
        return [item for item in messages if isinstance(item, dict)]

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


def _snowluma_history_event(item: Any, group_id: str) -> dict[str, Any]:
    if isinstance(item, dict):
        identifier = item.get("message_id")
        timestamp = item.get("time")
        post_type = item.get("post_type") or "message"
        message_type = item.get("message_type") or "group"
        if (
            type(identifier) in (str, int)
            and str(identifier).strip()
            and str(item.get("group_id") or group_id) == group_id
            and post_type in ("message", "message_sent")
            and message_type == "group"
            and type(timestamp) in (str, int)
        ):
            try:
                seconds = int(timestamp)
            except ValueError:
                seconds = 0
            if 0 < seconds < 253_402_300_800:
                return {
                    **item,
                    "group_id": group_id,
                    "post_type": post_type,
                    "message_type": message_type,
                    "time": seconds,
                }
    raise NapCatError("SnowLuma 历史消息缺少有效编号、时间或群号")
