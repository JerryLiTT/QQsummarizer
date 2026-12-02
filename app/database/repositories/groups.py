from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.models import Group


def list_groups(session: Session, *, enabled_only: bool = False) -> list[Group]:
    stmt = select(Group).order_by(Group.priority.desc(), Group.group_name, Group.group_id)
    if enabled_only:
        stmt = stmt.where(Group.enabled.is_(True))
    return list(session.scalars(stmt))


def get_group(session: Session, group_pk: int) -> Group | None:
    return session.get(Group, group_pk)


def get_group_by_qq(session: Session, group_id: str) -> Group | None:
    return session.scalar(select(Group).where(Group.group_id == group_id))


def get_or_create_group(session: Session, group_id: str, group_name: str = "") -> Group:
    group = get_group_by_qq(session, group_id)
    if group is None:
        group = Group(group_id=group_id, group_name=group_name, enabled=False)
        session.add(group)
        session.flush()
    elif group_name and group.group_name != group_name:
        group.group_name = group_name
    return group


def upsert_group_from_napcat(
    session: Session, group_id: str, group_name: str
) -> tuple[Group, bool]:
    group = get_group_by_qq(session, group_id)
    created = False
    if group is None:
        group = Group(group_id=group_id, group_name=group_name, enabled=False)
        session.add(group)
        created = True
    else:
        group.group_name = group_name
    session.flush()
    return group, created


def count_groups(session: Session, *, enabled_only: bool = True) -> int:
    stmt = select(func.count()).select_from(Group)
    if enabled_only:
        stmt = stmt.where(Group.enabled.is_(True))
    return int(session.scalar(stmt) or 0)
