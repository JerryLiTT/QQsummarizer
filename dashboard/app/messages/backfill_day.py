from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict
from pathlib import Path

from app.core.config import get_settings
from app.core.timezone import as_local, now_utc, period_for
from app.database.database import Database
from app.messages.backfill import MessageBackfill
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatClient


async def backfill_today() -> None:
    settings = get_settings()
    if not settings.database_path.is_file():
        raise SystemExit("找不到已部署的面板数据库")
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "http-token").read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit("缺少 OneBot 凭据")
    start = period_for(now_utc(), 24 * 60).start
    database = Database(settings.database_url)
    client = NapCatClient(settings.napcat_api_base, token, snowluma=True)
    try:
        collector = MessageCollector(database, client)
        stats = await MessageBackfill(database, client, collector, serve_summaries=False).run_once(
            lookback_hours=24, from_time=start,
        )
        print(json.dumps({"day_start": as_local(start).isoformat(), **asdict(stats)}, ensure_ascii=False), flush=True)
    finally:
        await client.close()
        database.dispose()


if __name__ == "__main__":
    asyncio.run(backfill_today())
