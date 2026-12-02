from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.database.models import AuditEvent, SystemConfig, User


def get_config(session: Session, key: str) -> Any:
    row = session.get(SystemConfig, key)
    return row.value if row is not None else None


def set_config(session: Session, key: str, value: Any, description: str = "") -> None:
    row = session.get(SystemConfig, key)
    if row is None:
        row = SystemConfig(key=key, value=value, description=description)
        session.add(row)
    else:
        row.value = value
        if description:
            row.description = description
    session.flush()


_SUMMARY_STYLE_FIELDS = {
    f"{part}-{field}" for part in ("title", "short", "long")
    for field in ("size", "light-color", "dark-color")
}


def valid_summary_style(value: object) -> dict[str, str | int]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for field, setting in value.items():
        if field not in _SUMMARY_STYLE_FIELDS:
            continue
        if field.endswith("-size"):
            if type(setting) is int and 14 <= setting <= 32:
                result[field] = setting
        elif isinstance(setting, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", setting):
            result[field] = setting.lower()
    return result


def summary_style(session: Session, user_id: int) -> dict | None:
    stored = get_config(session, f"_summary_style:{user_id}")
    return None if stored is None else valid_summary_style(stored)


def save_summary_style(session: Session, user_id: int, values: dict, *, action: str) -> dict:
    statement = insert(SystemConfig).values(key=f"_summary_style:{user_id}", value=values)
    if action == "import":
        statement = statement.on_conflict_do_nothing(index_elements=[SystemConfig.key])
    else:
        updated = statement.excluded.value
        if action == "update":
            updated = func.json_patch(SystemConfig.value, updated)
        statement = statement.on_conflict_do_update(
            index_elements=[SystemConfig.key],
            set_={"value": updated, "updated_at": statement.excluded.updated_at},
        )
    session.execute(statement)
    session.commit()
    return summary_style(session, user_id) or {}


def all_config(session: Session) -> dict[str, Any]:
    return {row.key: row.value for row in session.scalars(select(SystemConfig))}


def config_rows(session: Session) -> list[SystemConfig]:
    return list(session.scalars(select(SystemConfig).order_by(SystemConfig.key)))


def get_user(session: Session, user_id: int) -> User | None:
    return session.get(User, user_id)


def get_user_by_name(session: Session, username: str) -> User | None:
    return session.scalar(select(User).where(User.username == username))


def list_users(session: Session) -> list[User]:
    return list(session.scalars(select(User).order_by(User.id)))


def count_users(session: Session) -> int:
    from sqlalchemy import func

    return int(session.scalar(select(func.count()).select_from(User)) or 0)


def add_audit(
    session: Session,
    *,
    user: User | None,
    action: str,
    object_type: str = "",
    object_id: str | int = "",
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    event = AuditEvent(
        user_id=user.id if user else None,
        username=user.username if user else "system",
        action=action,
        object_type=object_type,
        object_id=str(object_id),
        details_json=details or {},
    )
    session.add(event)
    return event


def list_audit(
    session: Session, *, limit: int = 100, offset: int = 0
) -> tuple[list[AuditEvent], int]:
    from sqlalchemy import func

    total = int(session.scalar(select(func.count()).select_from(AuditEvent)) or 0)
    rows = list(
        session.scalars(
            select(AuditEvent)
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return rows, total
