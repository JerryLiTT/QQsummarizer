import asyncio
from contextlib import suppress
from types import SimpleNamespace

import pytest
import websockets

from app.lifespan import _message_backfill_loop
from app.napcat.connection_manager import ConnectionManager


async def test_cloud_backfill_preserves_reconnect_during_a_scan(db, monkeypatch):
    wake = asyncio.Event()
    first_scan = asyncio.Event()
    finish_first_scan = asyncio.Event()
    reconnected = asyncio.Event()
    second_scan = asyncio.Event()
    accepted_connections = 0
    successful_connections = 0
    scans = []
    monkeypatch.setattr("app.lifespan._BACKFILL_PENDING_SECONDS", 5)

    class OneBot:
        snowluma = True

        async def get_login_info(self):
            return {"user_id": 10001}

    class Backfill:
        async def run_once(self, *, lookback_hours, continuation_only=False):
            scans.append(continuation_only)
            if first_scan.is_set():
                second_scan.set()
                return SimpleNamespace(stored=0, pending=0, waiting=False)
            first_scan.set()
            await finish_first_scan.wait()
            return SimpleNamespace(stored=0, pending=1, waiting=False)

    def on_connected():
        nonlocal successful_connections
        successful_connections += 1
        wake.set()
        if successful_connections == 2:
            reconnected.set()

    async def on_event(_event):
        pass

    async def server(websocket):
        nonlocal accepted_connections
        accepted_connections += 1
        if accepted_connections == 1:
            await first_scan.wait()
            await websocket.close()
        else:
            await websocket.wait_closed()

    async with websockets.serve(server, "127.0.0.1", 0) as fixture:
        port = fixture.sockets[0].getsockname()[1]
        connection = ConnectionManager(
            f"ws://127.0.0.1:{port}", OneBot(), on_event, on_connected=on_connected,
        )
        task = asyncio.create_task(_message_backfill_loop(db, Backfill(), wake=wake))
        connection.start()
        try:
            await asyncio.wait_for(reconnected.wait(), timeout=5)
            finish_first_scan.set()
            await asyncio.wait_for(second_scan.wait(), timeout=1)
            assert scans == [False, False]
        finally:
            first_scan.set()
            task.cancel()
            await connection.stop()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.parametrize("waiting,pending", [(True, 0), (False, 1)])
async def test_cloud_backfill_retries_waiting_or_unfinished_scans_early(db, monkeypatch, waiting, pending):
    wake = asyncio.Event()
    wake.set()
    retried = asyncio.Event()
    scans = []
    monkeypatch.setattr("app.lifespan._BACKFILL_WAITING_SECONDS", 0.01)
    monkeypatch.setattr("app.lifespan._BACKFILL_PENDING_SECONDS", 0.01)

    class Backfill:
        async def run_once(self, *, lookback_hours, continuation_only=False):
            scans.append(continuation_only)
            if len(scans) == 2:
                retried.set()
            return SimpleNamespace(stored=0, waiting=waiting, pending=pending)

    task = asyncio.create_task(_message_backfill_loop(db, Backfill(), wake=wake))
    try:
        await asyncio.wait_for(retried.wait(), timeout=1)
        assert scans[:2] == [False, bool(pending)]
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
