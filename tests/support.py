"""Shared factories and deterministic fakes for the test suite.

The fakes live only under ``tests/``. They never claim real AI, Graph or
NapCat success on behalf of the production code; they simply give the tests a
controllable boundary so the surrounding application logic can be exercised
offline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from typing import Any

from app.ai.base import AIResult
from app.core.timezone import local_to_utc
from app.database.database import Database
from app.database.models import (
    EmailAccount,
    EmailSubscription,
    Group,
    MediaFile,
    Message,
    SummaryTask,
)
from app.database.repositories import emails as email_repo
from app.database.repositories import summaries as summary_repo
from app.napcat.client import NapCatError

ASIA_SHANGHAI = ZoneInfo("Asia/Shanghai")

FINAL_AI_TEXT = """【短总结】
本周期大家讨论了项目进度和报名安排。

【长总结】
第一段：项目进度按计划推进，负责人完成了接口联调。
第二段：活动报名截止时间为周五，需要在群里确认名单。

【我关注的事情】
[
  {"category": "项目", "title": "接口联调完成", "content": "负责人完成接口联调", "importance": "high", "source_message_ids": ["1"]},
  {"category": "报名", "title": "报名截止", "content": "周五截止，需要确认名单", "importance": "medium", "source_message_ids": ["2"]}
]
"""


def ai_text(
    short: str = "短总结内容。",
    long: str = "长总结内容。",
    focus: list[dict[str, Any]] | None = None,
) -> str:
    import json

    return (
        "【短总结】\n"
        f"{short}\n"
        "【长总结】\n"
        f"{long}\n"
        "【我关注的事情】\n"
        f"{json.dumps(focus or [], ensure_ascii=False)}"
    )


def beijing(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    """Naive UTC timestamp for a Beijing wall-clock moment."""
    return local_to_utc(
        datetime(year, month, day, hour, minute, tzinfo=ASIA_SHANGHAI)
    )


def utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).replace(
        tzinfo=None
    )


def create_group(
    db: Database,
    group_id: str = "10001",
    name: str = "测试群",
    *,
    enabled: bool = True,
    summary_enabled: bool = True,
    period: int = 60,
    priority: int = 100,
    include_self: bool = False,
    qq_send_enabled: bool = True,
    allow_email: bool = True,
    created_at: datetime | None = None,
) -> str:
    group = Group(
        group_id=group_id,
        group_name=name,
        enabled=enabled,
        summary_enabled=summary_enabled,
        summary_period_minutes=period,
        priority=priority,
        include_self_messages=include_self,
        qq_send_enabled=qq_send_enabled,
        allow_email=allow_email,
    )
    if created_at is not None:
        group.created_at = created_at
        group.updated_at = created_at
    with db.session() as session:
        session.add(group)
    return group_id


def add_message(
    db: Database,
    group_id: str,
    message_id: str,
    text: str,
    when: datetime,
    *,
    sender_id: str = "20001",
    sender_name: str = "张三",
    is_self: bool = False,
    recalled: bool = False,
    reply_to: str | None = None,
) -> int:
    message = Message(
        group_id=group_id,
        message_id=message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        message_time=when,
        message_type="group",
        text_content=text,
        message_segments_json=[
            {"type": "text", "data": {"text": text}}
        ],
        reply_to_message_id=reply_to,
        is_self_message=is_self,
        is_recalled=recalled,
        raw_json="{}",
    )
    with db.session() as session:
        session.add(message)
        session.flush()
        return message.id


def add_media(
    db: Database,
    group_id: str,
    message_id: str,
    media_type: str,
    when: datetime,
    *,
    sender_id: str = "20001",
    sender_name: str = "张三",
    filename: str = "file.bin",
    size: int = 1024,
    status: str = "downloaded",
    local_path: str = "",
    source_reference: str = "{}",
) -> int:
    media = MediaFile(
        group_id=group_id,
        message_id=message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        media_type=media_type,
        original_filename=filename,
        stored_filename=filename if status == "downloaded" else "",
        size_bytes=size,
        source_reference=source_reference,
        local_path=local_path,
        download_status=status,
        message_time=when,
    )
    with db.session() as session:
        session.add(media)
        session.flush()
        return media.id


def add_summary(
    db: Database,
    group_id: str,
    period_start: datetime,
    period_end: datetime,
    *,
    version: int | None = None,
    short: str = "本周期群内讨论了项目进度。",
    long: str = "本周期群内讨论了项目进度和报名安排。",
    focus: list[dict[str, Any]] | None = None,
    media_info: dict[str, Any] | None = None,
    provider: str = "deepseek",
    prompt_version_id: int | None = None,
    task_id: int | None = None,
    created_by: str = "scheduler",
    source_message_count: int = 1,
) -> int:
    with db.session() as session:
        if version is None:
            version = summary_repo.next_version(
                session, group_id, period_start, period_end
            )
        summary = summary_repo.create_summary(
            session,
            group_id=group_id,
            period_start=period_start,
            period_end=period_end,
            version=version,
            short_summary=short,
            long_summary=long,
            focus_points_json=focus or [],
            source_message_count=source_message_count,
            media_info_json=media_info or {"images": [], "videos": [], "files": []},
            warnings_json=[],
            ai_provider=provider,
            prompt_version_id=prompt_version_id,
            summary_task_id=task_id,
            created_by=created_by,
        )
        return summary.id


def add_summary_task(
    db: Database,
    group_id: str,
    period_start: datetime,
    period_end: datetime,
    *,
    status: str = "queued",
    is_auto: bool = True,
    error: str = "",
    attempt_count: int = 0,
    max_retries: int = 2,
    prompt_version_id: int | None = None,
    requested_by: str = "scheduler",
    created_at: datetime | None = None,
    priority: int = 100,
) -> int:
    task = SummaryTask(
        group_id=group_id,
        period_start=period_start,
        period_end=period_end,
        status=status,
        is_auto=is_auto,
        error=error,
        attempt_count=attempt_count,
        max_retries=max_retries,
        prompt_version_id=prompt_version_id,
        requested_by=requested_by,
        priority=priority,
    )
    if created_at is not None:
        task.created_at = created_at
        task.updated_at = created_at
    with db.session() as session:
        session.add(task)
        session.flush()
        return task.id


def add_subscription(
    db: Database,
    *,
    name: str = "测试订阅",
    group_ids: list[str] | None = None,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    enabled: bool = True,
    subject_template: str = "",
    body_config: dict[str, Any] | None = None,
) -> int:
    addresses: list[dict[str, Any]] = []
    for kind, values in (("to", to or []), ("cc", cc or []), ("bcc", bcc or [])):
        for address in values:
            addresses.append({"address_type": kind, "email_address": address})
    with db.session() as session:
        subscription = EmailSubscription(
            name=name,
            enabled=enabled,
            subject_template=subject_template,
            body_config_json=body_config or {},
        )
        session.add(subscription)
        session.flush()
        email_repo.set_addresses(session, subscription.id, addresses)
        email_repo.set_groups(session, subscription.id, group_ids or [])
        return subscription.id


def add_email_account(
    db: Database,
    *,
    email_address: str = "sender@example.com",
    signature: str = "QQSummarizer",
    reply_to: str = "",
    timezone_name: str = "Asia/Shanghai",
) -> None:
    with db.session() as session:
        account = email_repo.ensure_account(session)
        account.email_address = email_address
        account.signature = signature
        account.reply_to = reply_to
        account.timezone = timezone_name
        account.oauth_status = "connected"


class FakeAI:
    """Scripted provider manager compatible with ``SummaryService``."""

    def __init__(
        self,
        responses: list[Any] | None = None,
        *,
        provider: str = "deepseek",
        paused: bool = False,
    ) -> None:
        self.responses = list(responses or [])
        self.provider = provider
        self.paused = paused
        self.browser_available = True
        self.prompts: list[str] = []

    async def complete(self, prompt: str, *, preferred: str | None = None) -> AIResult:
        self.prompts.append(prompt)
        if self.responses:
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            text = str(item)
        elif "================ 本次总结数据" in prompt:
            text = FINAL_AI_TEXT
        else:
            text = f"第 {len(self.prompts)} 段中间摘要"
        return AIResult(
            text=text,
            provider=preferred or self.provider,
            duration_seconds=0.0,
        )


@dataclass
class FakeWebProvider:
    name: str
    display_name: str
    result: str = FINAL_AI_TEXT
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    async def complete(self, prompt: str, cfg: Any, pool: Any) -> str:
        self.calls.append(prompt)
        if self.error is not None:
            raise self.error
        return self.result

    async def check_login(self, cfg: Any, pool: Any) -> bool:
        return True

    def selectors(self, cfg: Any) -> dict[str, Any]:
        return {"input": []}


class FakeNapCat:
    def __init__(
        self,
        *,
        fail_on_calls: set[int] | None = None,
        get_msg_response: dict[str, Any] | None = None,
        history_messages: list[dict[str, Any]] | None = None,
        history_error: Exception | None = None,
    ) -> None:
        self.fail_on_calls = fail_on_calls or set()
        self.get_msg_response = get_msg_response
        self.history_messages = list(history_messages or [])
        self.history_error = history_error
        self.sent: list[tuple[str, str]] = []
        self.get_msg_calls: list[str] = []
        self.history_calls: list[dict[str, Any]] = []

    async def get_login_info(self) -> dict[str, Any]:
        return {"user_id": 99999, "nickname": "机器人"}

    async def get_group_msg_history(
        self,
        group_id: str,
        *,
        message_seq: str | None = None,
        count: int = 100,
        reverse_order: bool = True,
    ) -> list[dict[str, Any]]:
        self.history_calls.append(
            {
                "group_id": str(group_id),
                "message_seq": message_seq,
                "count": count,
                "reverse_order": reverse_order,
            }
        )
        if self.history_error is not None:
            raise self.history_error
        messages = [
            item
            for item in self.history_messages
            if str(item.get("group_id")) == str(group_id)
        ]
        if message_seq is None:
            return messages[-count:]
        index = next(
            (
                position
                for position, item in enumerate(messages)
                if str(item.get("message_id")) == str(message_seq)
            ),
            None,
        )
        if index is None:
            raise NapCatError("消息不存在")
        if reverse_order:
            start = max(0, index - count + 1)
            return messages[start : index + 1]
        return messages[index : index + count]

    async def send_private_msg(self, user_id: str, message: str) -> str:
        self.sent.append((str(user_id), message))
        if len(self.sent) in self.fail_on_calls:
            raise NapCatError("模拟 NapCat 发送失败")
        return f"mid-{len(self.sent)}"

    async def get_msg(self, message_id: str) -> dict[str, Any] | None:
        self.get_msg_calls.append(message_id)
        return self.get_msg_response


class FakeOAuth:
    def __init__(self, *, token: str = "access-token", error: Exception | None = None):
        self.token = token
        self.error = error
        self.reauth_errors: list[str] = []
        self.token_calls = 0

    async def get_token(self) -> str:
        self.token_calls += 1
        if self.error is not None:
            raise self.error
        return self.token

    def mark_needs_reauth(self, error: str) -> None:
        self.reauth_errors.append(error)


class FakeGraph:
    def __init__(self, errors: list[Exception] | None = None) -> None:
        self.errors = list(errors or [])
        self.calls: list[dict[str, Any]] = []

    async def send_mail(self, token: str, **kwargs: Any) -> None:
        self.calls.append({"token": token, **kwargs})
        if self.errors:
            raise self.errors.pop(0)


class RecordingNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, text: str) -> None:
        self.messages.append(text)


def set_configs(db: Database, values: dict[str, Any]) -> None:
    from app.services.config_service import ConfigService

    with db.session() as session:
        ConfigService(session).update(values)


def after_summary_callback(db: Database, qq: Any, notifier: Any):
    """The production callback used by ``app.lifespan`` to auto-send QQ."""
    from app.lifespan import _build_after_summary

    return _build_after_summary(
        SimpleNamespace(db=db, qq=qq, notifier=notifier)
    )


def make_messages(
    db: Database,
    group_id: str,
    start: datetime,
    count: int,
    *,
    prefix: str = "m",
) -> None:
    """Insert ``count`` messages one minute apart starting at ``start``."""
    with db.session() as session:
        for index in range(count):
            session.add(
                Message(
                    group_id=group_id,
                    message_id=f"{prefix}-{index}",
                    sender_id="20001",
                    sender_name="张三",
                    message_time=start + timedelta(minutes=index),
                    message_type="group",
                    text_content=f"第 {index} 条消息",
                    message_segments_json=[],
                    is_self_message=False,
                    is_recalled=False,
                    raw_json="{}",
                )
            )
