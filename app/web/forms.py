from __future__ import annotations

import re

from starlette.datastructures import FormData

from app.core.exceptions import ValidationError

_ADDRESS_SPLIT = re.compile(r"[,;\s]+")


def raw(form: FormData, name: str) -> str:
    return str(form.get(name) or "").strip()


def text(form: FormData, name: str, label: str, *, default: str = "", max_length: int = 500) -> str:
    value = raw(form, name) or default
    if len(value) > max_length:
        raise ValidationError(f"{label}长度不能超过 {max_length} 个字符")
    return value


def required_text(form: FormData, name: str, label: str, *, max_length: int = 500) -> str:
    value = text(form, name, label, max_length=max_length)
    if not value:
        raise ValidationError(f"{label}不能为空")
    return value


def flag(form: FormData, name: str) -> bool:
    return raw(form, name).lower() in {"1", "true", "on", "yes"}


def integer(
    form: FormData,
    name: str,
    label: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    value = raw(form, name)
    if not value:
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise ValidationError(f"{label}必须是整数") from exc
    if number < minimum or number > maximum:
        raise ValidationError(f"{label}必须在 {minimum} 到 {maximum} 之间")
    return number


def time_of_day(
    form: FormData,
    name: str,
    label: str,
    *,
    default_minutes: int = 0,
) -> int:
    """Parse an ``HH:MM`` input into minutes since midnight (0..1439)."""
    value = raw(form, name)
    if not value:
        return default_minutes
    try:
        hours_text, minutes_text = value.split(":")
        hours = int(hours_text)
        minutes = int(minutes_text)
    except (ValueError, TypeError):
        raise ValidationError(f"{label}格式应为 HH:MM") from None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValidationError(f"{label}必须是合法的 24 小时时间")
    return hours * 60 + minutes


def addresses(form: FormData, name: str) -> list[str]:
    value = raw(form, name)
    if not value:
        return []
    result: list[str] = []
    for part in _ADDRESS_SPLIT.split(value):
        item = part.strip()
        if item and item not in result:
            result.append(item)
    return result


def lines(form: FormData, name: str) -> list[str]:
    value = str(form.get(name) or "")
    return [line.strip() for line in value.splitlines() if line.strip()]
