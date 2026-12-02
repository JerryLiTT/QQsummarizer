from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import (
    FocusCategory,
    FocusKeyword,
    FocusRule,
    Prompt,
    PromptVersion,
)


def get_prompt(session: Session, group_id: str) -> Prompt | None:
    return session.scalar(select(Prompt).where(Prompt.group_id == group_id))


def ensure_prompt(session: Session, group_id: str) -> Prompt:
    prompt = get_prompt(session, group_id)
    if prompt is None:
        prompt = Prompt(group_id=group_id)
        session.add(prompt)
        session.flush()
    return prompt


def current_version(session: Session, group_id: str) -> PromptVersion | None:
    prompt = get_prompt(session, group_id)
    if prompt is None or prompt.current_version_id is None:
        return None
    return session.get(PromptVersion, prompt.current_version_id)


def get_version(session: Session, version_id: int) -> PromptVersion | None:
    return session.get(PromptVersion, version_id)


def save_version(
    session: Session,
    group_id: str,
    content: str,
    *,
    template_name: str = "",
    created_by: str = "system",
) -> PromptVersion:
    prompt = ensure_prompt(session, group_id)
    latest = session.scalar(
        select(PromptVersion)
        .where(PromptVersion.prompt_id == prompt.id)
        .order_by(PromptVersion.version_number.desc())
        .limit(1)
    )
    version = PromptVersion(
        prompt_id=prompt.id,
        version_number=(latest.version_number + 1) if latest else 1,
        content=content,
        template_name=template_name,
        created_by=created_by,
    )
    session.add(version)
    session.flush()
    prompt.current_version_id = version.id
    return version


def list_versions(session: Session, group_id: str) -> list[PromptVersion]:
    prompt = get_prompt(session, group_id)
    if prompt is None:
        return []
    return list(
        session.scalars(
            select(PromptVersion)
            .where(PromptVersion.prompt_id == prompt.id)
            .order_by(PromptVersion.version_number.desc())
        )
    )


def categories(session: Session, group_id: str, *, enabled_only: bool = False) -> list[FocusCategory]:
    stmt = (
        select(FocusCategory)
        .where(FocusCategory.group_id == group_id)
        .order_by(FocusCategory.sort_order, FocusCategory.id)
    )
    if enabled_only:
        stmt = stmt.where(FocusCategory.enabled.is_(True))
    return list(session.scalars(stmt))


def get_category(session: Session, category_id: int) -> FocusCategory | None:
    return session.get(FocusCategory, category_id)


def keywords(session: Session, group_id: str, *, enabled_only: bool = False) -> list[FocusKeyword]:
    stmt = (
        select(FocusKeyword)
        .where(FocusKeyword.group_id == group_id)
        .order_by(FocusKeyword.id)
    )
    if enabled_only:
        stmt = stmt.where(FocusKeyword.enabled.is_(True))
    return list(session.scalars(stmt))


def get_keyword(session: Session, keyword_id: int) -> FocusKeyword | None:
    return session.get(FocusKeyword, keyword_id)


def rules(session: Session, group_id: str, *, enabled_only: bool = False) -> list[FocusRule]:
    stmt = (
        select(FocusRule)
        .where(FocusRule.group_id == group_id)
        .order_by(FocusRule.id)
    )
    if enabled_only:
        stmt = stmt.where(FocusRule.enabled.is_(True))
    return list(session.scalars(stmt))


def get_rule(session: Session, rule_id: int) -> FocusRule | None:
    return session.get(FocusRule, rule_id)
