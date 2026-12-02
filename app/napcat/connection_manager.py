from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import websockets

from app.core.timezone import now_utc
from app.napcat.client import NapCatClient, NapCatError

logger = logging.getLogger(__name__)

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class ConnectionStatus:
    connected: bool = False
    self_id: str = ""
    connected_at: datetime | None = None
    last_event_at: datetime | None = None
    last_error: str = ""
    reconnect_count: int = 0


class ConnectionManager:
    def __init__(
        self,
        ws_url: str,
        client: NapCatClient,
        handler: EventHandler,
        *,
        access_token: str | None = None,
    ) -> None:
        self._ws_url = ws_url
        self._client = client
        self._handler = handler
        self._token = access_token
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.status = ConnectionStatus()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="napcat-ws")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.status.connected = False

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._connect_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status.connected = False
                self.status.last_error = f"{type(exc).__name__}: {exc}"
                self.status.reconnect_count += 1
                logger.warning(
                    "NapCat WebSocket 断开，%.0f 秒后重连: %s", backoff, self.status.last_error
                )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(60.0, backoff * 2)

    async def _connect_once(self) -> None:
        if not self.status.self_id:
            try:
                info = await self._client.get_login_info()
                self.status.self_id = str(info.get("user_id") or "")
            except NapCatError as exc:
                logger.debug("获取 NapCat 登录信息失败: %s", exc)

        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        async with websockets.connect(
            self._ws_url,
            additional_headers=headers or None,
            open_timeout=15,
            ping_interval=30,
            ping_timeout=15,
            max_size=16 * 1024 * 1024,
        ) as websocket:
            self.status.connected = True
            self.status.connected_at = now_utc()
            self.status.last_error = ""
            logger.info("NapCat WebSocket 已连接")
            while not self._stop.is_set():
                raw = await websocket.recv()
                self.status.last_event_at = now_utc()
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("忽略无法解析的 NapCat 事件")
                    continue
                if not isinstance(payload, dict):
                    continue
                if "echo" in payload and "post_type" not in payload:
                    continue
                if payload.get("self_id"):
                    self.status.self_id = str(payload["self_id"])
                try:
                    await self._handler(payload)
                except Exception:
                    logger.exception("处理 NapCat 事件失败")
        self.status.connected = False
