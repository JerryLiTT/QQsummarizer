from __future__ import annotations

import logging

from app.database.database import Database
from app.napcat.client import NapCatClient, NapCatError
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)


class AdminNotifier:
    """Best-effort QQ notification. Never raises into the caller's workflow."""

    def __init__(self, db: Database, client: NapCatClient) -> None:
        self._db = db
        self._client = client

    async def __call__(self, text: str) -> None:
        with self._db.session() as session:
            config = ConfigService(session)
            admin_qq = config.get_str("admin_qq").strip()
            enabled = config.get_bool("notify_failures")
        if not admin_qq or not admin_qq.isdigit():
            logger.info("未配置管理员 QQ，跳过通知")
            return
        if not enabled:
            return
        try:
            await self._client.send_private_msg(admin_qq, text)
        except NapCatError as exc:
            logger.warning("管理员通知发送失败: %s", exc)
        except Exception:
            logger.warning("管理员通知发送异常", exc_info=True)
