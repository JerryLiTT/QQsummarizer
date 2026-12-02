from __future__ import annotations

from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.database.models import SystemConfig


SCREEN_INTERVAL_MIN = 2
SCREEN_INTERVAL_MAX = 300
_CONFIG_KEY = "qq_login_screen_settings"


class ScreenSettings(TypedDict):
    enabled: bool
    interval_seconds: int


def get_screen_settings(session: Session) -> ScreenSettings:
    value = session.scalar(select(SystemConfig.value).where(SystemConfig.key == _CONFIG_KEY))
    return value if value is not None else {"enabled": True, "interval_seconds": 5}


def save_screen_settings(session: Session, settings: ScreenSettings) -> None:
    statement = insert(SystemConfig).values(
        key=_CONFIG_KEY, value=settings, description="QQ 登录截图传输设置",
    )
    session.execute(statement.on_conflict_do_update(
        index_elements=[SystemConfig.key], set_={"value": statement.excluded.value, "updated_at": now_utc()},
    ))
