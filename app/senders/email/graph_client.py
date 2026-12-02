from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.exceptions import AuthExpired, PermanentSendFailure, SendFailed, UncertainDelivery

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class GraphClient:
    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._http = http_client or httpx.AsyncClient(
            base_url=GRAPH_BASE, timeout=httpx.Timeout(60.0, connect=15.0)
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def get_me(self, access_token: str) -> dict[str, Any]:
        try:
            response = await self._http.get(
                "/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.HTTPError as exc:
            raise SendFailed(f"Graph 连接失败: {type(exc).__name__}") from exc
        if response.status_code == 401:
            raise AuthExpired("Microsoft Graph 授权已失效")
        if response.status_code >= 400:
            raise SendFailed(
                f"Graph /me 请求失败（HTTP {response.status_code}）"
            )
        return response.json()

    async def send_mail(
        self,
        access_token: str,
        *,
        subject: str,
        body_html: str,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        reply_to: str | None = None,
    ) -> None:
        def recipients(addresses: list[str]) -> list[dict[str, Any]]:
            return [
                {"emailAddress": {"address": address}}
                for address in addresses
                if address
            ]

        message: dict[str, Any] = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": body_html},
            "toRecipients": recipients(to),
        }
        if cc:
            message["ccRecipients"] = recipients(cc)
        if bcc:
            message["bccRecipients"] = recipients(bcc)
        if reply_to:
            message["replyTo"] = recipients([reply_to])
        payload = {"message": message, "saveToSentItems": True}

        try:
            response = await self._http.post(
                "/me/sendMail",
                headers={"Authorization": f"Bearer {access_token}"},
                json=payload,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            # The request may or may not have reached Graph.
            raise UncertainDelivery(
                f"Graph 请求结果不确定: {type(exc).__name__}"
            ) from exc
        except httpx.HTTPError as exc:
            raise SendFailed(f"Graph 请求失败: {type(exc).__name__}") from exc

        if response.status_code == 202:
            return
        if response.status_code == 401:
            raise AuthExpired("Microsoft Graph 授权已失效，需要重新授权")
        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
            raise SendFailed("Graph 请求被限流（429）", retry_after=retry_after)
        if response.status_code >= 500:
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
            raise SendFailed(
                f"Graph 服务端错误（HTTP {response.status_code}）",
                retry_after=retry_after,
            )
        if response.status_code >= 400:
            detail = _safe_error_detail(response)
            raise PermanentSendFailure(
                f"Graph 拒绝了请求（HTTP {response.status_code}）{detail}"
            )
        raise SendFailed(f"Graph 返回了未预期的状态码 {response.status_code}")


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(1.0, float(value))
    except ValueError:
        return None


def _safe_error_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
        error = data.get("error") or {}
        code = error.get("code") or ""
        message = error.get("message") or ""
        text = f"{code}: {message}".strip(": ")
        return f" - {text[:300]}" if text else ""
    except ValueError:
        return ""
