from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import ValidationError
from app.database.models import EmailSubscription, Group
from app.database.repositories import emails as email_repo
from app.services.config_service import ConfigService

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ADDRESS_TYPES = ("to", "cc", "bcc")


def normalize_email(value: str) -> str:
    return value.strip().lower()


def validate_email(value: str) -> str:
    normalized = normalize_email(value)
    if not _EMAIL_RE.match(normalized):
        raise ValidationError(f"邮箱地址格式不正确: {value}")
    return normalized


def resolve_recipients(session: Session, subscription_id: int) -> dict[str, list[str]]:
    rows = email_repo.subscription_addresses(session, subscription_id)
    recipient_ids = {row.recipient_id for row in rows if row.recipient_id}
    disabled: set[int] = set()
    if recipient_ids:
        from app.database.models import EmailRecipient

        recipients = session.scalars(
            select(EmailRecipient).where(EmailRecipient.id.in_(recipient_ids))
        )
        disabled = {r.id for r in recipients if not r.enabled}
    seen: set[str] = set()
    result: dict[str, list[str]] = {kind: [] for kind in _ADDRESS_TYPES}
    for kind in _ADDRESS_TYPES:
        for row in rows:
            if row.address_type != kind:
                continue
            if row.recipient_id in disabled:
                continue
            address = normalize_email(row.email_address)
            if not address or address in seen:
                continue
            if not _EMAIL_RE.match(address):
                continue
            seen.add(address)
            result[kind].append(address)
    return result


def body_config(session: Session, subscription: EmailSubscription) -> dict[str, Any]:
    defaults = ConfigService(session).get("email_body_config") or {}
    config = dict(defaults) if isinstance(defaults, dict) else {}
    overrides = subscription.body_config_json or {}
    if isinstance(overrides, dict):
        config.update(overrides)
    return config


def subscription_groups(session: Session, subscription_id: int) -> list[Group]:
    group_ids = email_repo.subscription_groups(session, subscription_id)
    if not group_ids:
        return []
    rows = list(
        session.scalars(select(Group).where(Group.group_id.in_(group_ids)))
    )
    order = {group_id: index for index, group_id in enumerate(group_ids)}
    rows.sort(key=lambda group: order.get(group.group_id, 0))
    return rows


def subscription_detail(session: Session, subscription: EmailSubscription) -> dict[str, Any]:
    addresses = email_repo.subscription_addresses(session, subscription.id)
    groups = subscription_groups(session, subscription.id)
    return {
        "id": subscription.id,
        "name": subscription.name,
        "enabled": subscription.enabled,
        "subject_template": subscription.subject_template,
        "body_config": body_config(session, subscription),
        "to": [row.email_address for row in addresses if row.address_type == "to"],
        "cc": [row.email_address for row in addresses if row.address_type == "cc"],
        "bcc": [row.email_address for row in addresses if row.address_type == "bcc"],
        "group_ids": [group.group_id for group in groups],
        "group_names": [group.group_name for group in groups],
        "created_at": subscription.created_at.isoformat(),
        "updated_at": subscription.updated_at.isoformat(),
    }
