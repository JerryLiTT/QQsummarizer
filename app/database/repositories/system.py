from __future__ import annotations

from typing import Any

from sqlalchemy import select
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
