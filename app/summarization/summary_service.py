from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.provider_manager import ProviderManager
from app.core.exceptions import ProviderError, ProviderLoginRequired, ValidationError
from app.core.timezone import Period, window_for
from app.database.database import Database
from app.database.models import Group, Message, Summary, SummaryChunk, SummaryTask
from app.database.repositories import messages as message_repo
from app.database.repositories import prompts as prompt_repo
from app.database.repositories import summaries as summary_repo
from app.summarization.context_builder import (
    ChunkPlan,
    ContextBundle,
    chunk_messages,
)
from app.summarization.prompt_builder import (
    build_chunk_prompt,
    build_correction_prompt,
    build_final_prompt,
)
from app.summarization.prompt_parser import parse_summary
from app.summarization.prompt_templates import DEFAULT_GROUP_PROMPT
from app.summarization.summary_validator import (
    finalize_after_correction,
    validate_summary,
)
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

AfterSummary = Callable[[int], Awaitable[None]]

CHUNK_SIZE = 1000


@dataclass
class _TaskContext:
    task_id: int
    group_id: str
    group_name: str
    include_self: bool
    qq_send_enabled: bool
    period: Period
    messages: list[Message]
    prompt_content: str
    prompt_version_id: int | None
    categories: list[str]
    keywords: list[str]
    rules: list[str]
    previous_summary: str
    previous_messages: list[Message]
    max_long_chars: int
    short_target_chars: int
    media_info: dict[str, object]
    preferred_provider: str | None
    requested_by: str


class SummaryService:
    def __init__(
        self,
        db: Database,
        providers: ProviderManager,
        *,
        after_summary: AfterSummary | None = None,
    ) -> None:
        self._db = db
        self._providers = providers
        self._after_summary = after_summary

    def set_after_summary(self, callback: AfterSummary) -> None:
        self._after_summary = callback

    # ------------------------------------------------------------------ public

    async def process_next(self) -> Summary | None:
        if self._providers.paused:
            return None
        task_id = self._claim()
        if task_id is None:
            return None
        try:
            summary = await self._execute(task_id)
        except ProviderLoginRequired as exc:
            self._requeue_after_login(task_id, str(exc))
            return None
        except ProviderError as exc:
            self._finish_failed(task_id, str(exc))
            return None
        except ValidationError as exc:
            self._finish_failed(task_id, str(exc))
            return None
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("总结任务出现未预期错误 task=%s", task_id)
            self._retry_or_fail(task_id, f"{type(exc).__name__}: {exc}")
            return None

        if summary is not None and self._after_summary is not None:
            try:
                await self._after_summary(summary.id)
            except Exception:
                logger.warning("总结保存后的后续动作失败 summary=%s", summary.id, exc_info=True)
        return summary

    def retry_task(self, task_id: int) -> SummaryTask:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is None:
                raise ValidationError("总结任务不存在")
            if task.status == "running":
                raise ValidationError("任务正在执行中，不能重试")
            task.status = "queued"
            task.error = ""
            task.finished_at = None
            task.attempt_count = 0
            for chunk in summary_repo.task_chunks(session, task_id):
                if chunk.status in ("running", "failed"):
                    chunk.status = "pending"
                    chunk.error = ""
            session.flush()
            session.refresh(task)
            return task

    # ----------------------------------------------------------------- internal

    def _claim(self) -> int | None:
        with self._db.session() as session:
            if self._providers.paused:
                return None
            task = summary_repo.claim_next_task(session)
            return task.id if task is not None else None

    def _load_context(self, task_id: int) -> _TaskContext | None:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is None:
                return None
            group = session.scalar(select(Group).where(Group.group_id == task.group_id))
            if group is None:
                raise ValidationError("总结任务对应的群不存在")
            period = Period(task.period_start, task.period_end)
            include_self = bool(group.include_self_messages)
            messages = message_repo.period_messages(
                session,
                group.group_id,
                period.start,
                period.end,
                include_self=include_self,
            )
            version = (
                prompt_repo.get_version(session, task.prompt_version_id)
                if task.prompt_version_id
                else prompt_repo.current_version(session, group.group_id)
            )
            categories = [
                item.name
                for item in prompt_repo.categories(
                    session, group.group_id, enabled_only=True
                )
            ]
            keywords = [
                item.keyword
                for item in prompt_repo.keywords(
                    session, group.group_id, enabled_only=True
                )
            ]
            rules = [
                item.rule_text
                for item in prompt_repo.rules(
                    session, group.group_id, enabled_only=True
                )
            ]
            minutes = max(1, group.summary_period_minutes)
            first = max(0, min(int(group.daily_first_minutes or 0), 1439))
            previous = window_for(period.start - timedelta(seconds=1), minutes, first)
            previous_summary = summary_repo.latest_summary_for_period(
                session, group.group_id, previous.start, previous.end
            )
            before_previous = window_for(
                previous.start - timedelta(seconds=1), minutes, first
            )
            previous_messages = message_repo.last_messages_in_period(
                session,
                group.group_id,
                before_previous.start,
                before_previous.end,
                limit=50,
                include_self=include_self,
            )
            config = ConfigService(session)
            max_long = config.get_int("summary_long_max_chars")
            short_target = config.get_int("summary_short_target_chars")
            media_info = message_repo.media_info_for_period(
                session,
                group.group_id,
                period.start,
                period.end,
                include_self=include_self,
            )
            preferred = task.ai_provider if not task.is_auto else None
            return _TaskContext(
                task_id=task.id,
                group_id=group.group_id,
                group_name=group.group_name or group.group_id,
                include_self=include_self,
                qq_send_enabled=bool(group.qq_send_enabled),
                period=period,
                messages=messages,
                prompt_content=(version.content if version else DEFAULT_GROUP_PROMPT),
                prompt_version_id=version.id if version else None,
                categories=categories,
                keywords=keywords,
                rules=rules,
                previous_summary=previous_summary.long_summary if previous_summary else "",
                previous_messages=previous_messages,
                max_long_chars=max_long,
                short_target_chars=short_target,
                media_info=media_info,
                preferred_provider=(
                    preferred if preferred in ("deepseek", "doubao") else None
                ),
                requested_by=task.requested_by,
            )

    async def _execute(self, task_id: int) -> Summary | None:
        existing = self._summary_for_task(task_id)
        if existing is not None:
            self._finish_success(task_id, existing.ai_provider or "")
            return existing

        ctx = self._load_context(task_id)
        if ctx is None:
            return None
        if not ctx.messages:
            self._finish_status(task_id, "empty", "本周期没有消息，未调用 AI")
            return None

        chunk_summaries: list[str] = []
        if len(ctx.messages) > CHUNK_SIZE:
            chunk_summaries = await self._run_chunks(ctx)

        bundle = ContextBundle(
            group_name=ctx.group_name,
            period_start=ctx.period.start,
            period_end=ctx.period.end,
            messages=[] if chunk_summaries else ctx.messages,
            previous_summary=ctx.previous_summary,
            previous_messages=ctx.previous_messages,
            categories=ctx.categories,
            keywords=ctx.keywords,
            rules=ctx.rules,
            prompt_content=ctx.prompt_content,
            prompt_version_id=ctx.prompt_version_id,
            chunk_summaries=chunk_summaries,
        )
        prompt = build_final_prompt(bundle)
        result = await self._providers.complete(
            prompt, preferred=ctx.preferred_provider
        )
        validated = await self._parse_and_validate(
            result.text,
            prompt=prompt,
            preferred=ctx.preferred_provider,
            max_long_chars=ctx.max_long_chars,
            short_target_chars=ctx.short_target_chars,
        )
        summary = self._save_summary(ctx, validated, ai_provider=result.provider)
        self._finish_success(task_id, result.provider)
        return summary

    async def _run_chunks(self, ctx: _TaskContext) -> list[str]:
        plans = chunk_messages(ctx.messages, CHUNK_SIZE)  # type: ignore[arg-type]
        records = self._ensure_chunks(ctx.task_id, plans)
        by_index = {plan.chunk_index: plan for plan in plans}
        summaries: list[str] = []
        total = len(plans)
        for record in records:
            plan = by_index.get(record.chunk_index)
            if plan is None:
                raise ValidationError("分块记录与消息不一致，请重试任务")
            if record.status == "success" and record.interim_summary.strip():
                summaries.append(record.interim_summary)
                continue
            self._mark_chunk_running(record.id)
            prompt = build_chunk_prompt(
                group_name=ctx.group_name,
                chunk_index=plan.chunk_index,
                chunk_total=total,
                messages=plan.messages,
                categories=ctx.categories,
                keywords=ctx.keywords,
                rules=ctx.rules,
            )
            try:
                result = await self._providers.complete(
                    prompt, preferred=ctx.preferred_provider
                )
            except ProviderLoginRequired:
                self._reset_chunk(record.id)
                raise
            except ProviderError as exc:
                self._fail_chunk(record.id, str(exc))
                raise
            except Exception as exc:
                self._fail_chunk(record.id, f"{type(exc).__name__}: {exc}")
                raise
            self._save_chunk(record.id, result.text, result.provider)
            summaries.append(result.text)
        return summaries

    async def _parse_and_validate(
        self,
        text: str,
        *,
        prompt: str,
        preferred: str | None,
        max_long_chars: int,
        short_target_chars: int,
    ):
        parsed = parse_summary(text)
        validation = validate_summary(
            parsed,
            max_long_chars=max_long_chars,
            short_target_chars=short_target_chars,
        )
        if validation.valid and validation.summary is not None:
            return validation.summary

        correction_prompt = build_correction_prompt(
            reason=validation.correction_reason,
            original_prompt=prompt,
            previous_output=text,
            max_chars=max_long_chars,
        )
        try:
            corrected = await self._providers.complete(
                correction_prompt, preferred=preferred
            )
        except ProviderLoginRequired:
            raise
        except ProviderError as exc:
            raise ValidationError(
                f"AI 输出不符合格式且修正失败：{validation.correction_reason}；{exc}"
            ) from exc
        parsed_corrected = parse_summary(corrected.text)
        second = validate_summary(
            parsed_corrected,
            max_long_chars=max_long_chars,
            short_target_chars=short_target_chars,
        )
        if second.valid and second.summary is not None:
            return second.summary
        final = finalize_after_correction(
            parsed_corrected,
            max_long_chars=max_long_chars,
            short_target_chars=short_target_chars,
        )
        if final is None:
            missing = parsed_corrected.missing_sections or [
                second.correction_reason
            ]
            raise ValidationError(
                "AI 输出缺少短总结或长总结，修正后仍不可用："
                + "；".join(missing)
            )
        return final

    # ------------------------------------------------------------------- state

    def _summary_for_task(self, task_id: int) -> Summary | None:
        with self._db.session() as session:
            return session.scalar(
                select(Summary).where(Summary.summary_task_id == task_id).limit(1)
            )

    def _ensure_chunks(
        self, task_id: int, plans: list[ChunkPlan]
    ) -> list[SummaryChunk]:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is None:
                raise ValidationError("总结任务不存在")
            existing = summary_repo.task_chunks(session, task_id)
            if not existing:
                summary_repo.create_chunks(
                    session,
                    task,
                    [
                        {
                            "chunk_index": plan.chunk_index,
                            "message_start_id": plan.message_start_id,
                            "message_end_id": plan.message_end_id,
                            "message_count": plan.message_count,
                        }
                        for plan in plans
                    ],
                )
                existing = summary_repo.task_chunks(session, task_id)
            for record in existing:
                session.expunge(record)
            return existing

    def _mark_chunk_running(self, chunk_id: int) -> None:
        with self._db.session() as session:
            chunk = session.get(SummaryChunk, chunk_id)
            if chunk is not None:
                chunk.status = "running"
                chunk.attempt_count += 1

    def _save_chunk(self, chunk_id: int, text: str, provider: str) -> None:
        with self._db.session() as session:
            chunk = session.get(SummaryChunk, chunk_id)
            if chunk is not None:
                chunk.status = "success"
                chunk.interim_summary = text
                chunk.ai_provider = provider
                chunk.error = ""

    def _fail_chunk(self, chunk_id: int, error: str) -> None:
        with self._db.session() as session:
            chunk = session.get(SummaryChunk, chunk_id)
            if chunk is not None:
                chunk.status = "failed"
                chunk.error = error[:4000]

    def _reset_chunk(self, chunk_id: int) -> None:
        with self._db.session() as session:
            chunk = session.get(SummaryChunk, chunk_id)
            if chunk is not None and chunk.status == "running":
                chunk.status = "pending"

    def _save_summary(self, ctx: _TaskContext, validated, *, ai_provider: str) -> Summary:
        with self._db.session() as session:
            task = session.get(SummaryTask, ctx.task_id)
            if task is None:
                raise ValidationError("总结任务不存在")
            version = summary_repo.next_version(
                session, ctx.group_id, ctx.period.start, ctx.period.end
            )
            summary = summary_repo.create_summary(
                session,
                group_id=ctx.group_id,
                period_start=ctx.period.start,
                period_end=ctx.period.end,
                version=version,
                short_summary=validated.short_summary,
                long_summary=validated.long_summary,
                focus_points_json=validated.focus_points,
                source_message_count=len(ctx.messages),
                media_info_json=ctx.media_info,
                warnings_json=validated.warnings,
                ai_provider=ai_provider,
                prompt_version_id=ctx.prompt_version_id,
                summary_task_id=task.id,
                created_by=ctx.requested_by,
            )
            task.ai_provider = ai_provider
            session.flush()
            session.refresh(summary)
            return summary

    def _finish_success(self, task_id: int, provider: str) -> None:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is None:
                return
            task.ai_provider = provider
            summary_repo.finish_task(session, task, "success")

    def _finish_failed(self, task_id: int, error: str) -> None:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is not None:
                summary_repo.finish_task(session, task, "failed", error=error)

    def _finish_status(self, task_id: int, status: str, message: str) -> None:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is not None:
                summary_repo.finish_task(session, task, status, error=message)

    def _requeue_after_login(self, task_id: int, error: str) -> None:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is not None:
                task.status = "queued"
                task.error = error[:4000]
                task.finished_at = None
            for chunk in summary_repo.task_chunks(session, task_id):
                if chunk.status == "running":
                    chunk.status = "pending"

    def _retry_or_fail(self, task_id: int, error: str) -> None:
        with self._db.session() as session:
            task = session.get(SummaryTask, task_id)
            if task is None:
                return
            if task.attempt_count <= task.max_retries:
                task.status = "queued"
                task.error = error[:4000]
                task.finished_at = None
            else:
                summary_repo.finish_task(session, task, "failed", error=error)
            for chunk in summary_repo.task_chunks(session, task_id):
                if chunk.status == "running":
                    chunk.status = "pending"
