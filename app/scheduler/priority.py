from __future__ import annotations

from app.database.models import Group


def group_sort_key(group: Group) -> tuple[int, str, str]:
    """High priority first, then a stable name/id order."""
    return (-int(group.priority), group.group_name or "", group.group_id)
