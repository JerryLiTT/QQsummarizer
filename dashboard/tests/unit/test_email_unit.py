from __future__ import annotations

from datetime import timedelta

from app.core.exceptions import SendFailed
from app.database.models import EmailRecipient, EmailSubscription
from app.database.repositories import emails as email_repo
from app.senders.email import retry_policy as email_retry
from app.senders.email.digest_builder import EmailDigest, build_digest
from app.senders.email.email_renderer import build_subject, render_email
from app.senders.email.idempotency import (
    auto_key,
    manual_key,
    summary_version_set,
)
from app.senders.email.subscription_service import (
    normalize_email,
    resolve_recipients,
    validate_email,
)
from app.senders.qq.qq_retry import backoff_seconds as qq_backoff
from tests.support import (
    add_summary,
    add_subscription,
    beijing,
    create_group,
)


def _bare_digest(**overrides) -> EmailDigest:
    values = {
        "subscription_id": 1,
        "subscription_name": "每日总结",
        "period_start": beijing(2026, 10, 3, 10, 0),
        "period_end": beijing(2026, 10, 3, 11, 0),
        "groups": [],
        "total_messages": 12,
        "active_group_count": 2,
        "recipients": {"to": ["a@example.com"], "cc": [], "bcc": []},
        "body_config": {},
        "signature": "",
        "reply_to": "",
        "timezone": "Asia/Shanghai",
        "subject_template": "",
        "ready": True,
    }
    values.update(overrides)
    return EmailDigest(**values)


def test_email_address_normalization_and_validation():
    assert normalize_email("  A@Example.COM ") == "a@example.com"
    assert validate_email("a@example.com") == "a@example.com"
    for invalid in ("", "abc", "a@", "@b.com", "a b@c.com"):
        try:
            validate_email(invalid)
        except Exception as exc:  # ValidationError
            assert "邮箱地址格式不正确" in str(exc)
        else:  # pragma: no cover - failure path
            raise AssertionError(f"{invalid} should be rejected")


def test_to_cc_bcc_dedupe_prefers_to_then_cc_then_bcc(db):
    create_group(db)
    with db.session() as session:
        disabled = EmailRecipient(
            display_name="停用收件人",
            email_address="disabled@example.com",
            enabled=False,
        )
        session.add(disabled)
        session.flush()
        subscription = EmailSubscription(name="订阅")
        session.add(subscription)
        session.flush()
        email_repo.set_addresses(
            session,
            subscription.id,
            [
                {"address_type": "to", "email_address": "A@Example.com"},
                {"address_type": "cc", "email_address": "a@example.com"},
                {"address_type": "to", "email_address": "b@example.com"},
                {"address_type": "cc", "email_address": "d@example.com"},
                {"address_type": "bcc", "email_address": "c@example.com"},
                {"address_type": "bcc", "email_address": "d@example.com"},
                {
                    "address_type": "to",
                    "email_address": "disabled@example.com",
                    "recipient_id": disabled.id,
                },
            ],
        )
        subscription_id = subscription.id
    with db.session() as session:
        recipients = resolve_recipients(session, subscription_id)
    assert recipients == {
        "to": ["a@example.com", "b@example.com"],
        "cc": ["d@example.com"],
        "bcc": ["c@example.com"],
    }


def test_subject_uses_template_and_period_display():
    digest = _bare_digest(
        subject_template="日报 {date} {time} 共{total_messages}条/{active_group_count}群"
    )
    assert build_subject(digest) == "日报 2026-10-03 10:00 共12条/2群"


def test_default_subject_contains_counts_and_range():
    subject = build_subject(_bare_digest())
    assert "【QQ群总结】12条消息" in subject
    assert "2个有消息的群" in subject
    assert "2026-10-03 10:00-10:59" in subject


def test_subject_malformed_template_falls_back_to_default():
    subject = build_subject(_bare_digest(subject_template="群总结 {oops"))
    assert "12条消息" in subject
    assert "2个有消息的群" in subject


def test_subject_is_single_line_and_bounded():
    subject = build_subject(
        _bare_digest(subject_template="第一行\n第二行 " + "长" * 1000)
    )
    assert "\n" not in subject
    assert len(subject) <= 500


def test_idempotency_versions_are_stable_and_order_independent():
    first = summary_version_set([("1", 2), ("2", 1)])
    second = summary_version_set([("2", 1), ("1", 2), ("1", 2)])
    assert first == second
    assert summary_version_set([]) == "none"
    assert summary_version_set([("1", 1)]) != summary_version_set([("1", 2)])

    start = beijing(2026, 10, 3, 10, 0)
    end = beijing(2026, 10, 3, 11, 0)
    key1 = auto_key(1, start, end, [("1", 1)])
    key2 = auto_key(1, start, end, [("1", 1)])
    assert key1 == key2
    assert key1.startswith("email:1:")


def test_manual_idempotency_keys_are_unique():
    start = beijing(2026, 10, 3, 10, 0)
    end = beijing(2026, 10, 3, 11, 0)
    keys = {manual_key(1, start, end, [("1", 1)]) for _ in range(5)}
    assert len(keys) == 5
    assert all(key.startswith("email-manual:1:") for key in keys)


def test_email_and_qq_backoff_are_bounded():
    assert [email_retry.backoff_seconds(n) for n in (1, 2, 3)] == [60.0, 120.0, 240.0]
    assert email_retry.backoff_seconds(20) == 1800.0
    assert email_retry.delay_for(1, 300) == 300.0
    assert email_retry.delay_for(2, 10) == 120.0
    assert email_retry.delay_for(10, 99999) == 1800.0
    assert [qq_backoff(n) for n in (1, 2, 3)] == [30, 60, 120]
    assert qq_backoff(20) == 1800


def test_empty_period_digest_is_ready_and_says_no_messages(db):
    group_id = create_group(db)
    subscription_id = add_subscription(db, group_ids=[group_id], to=["a@example.com"])
    with db.session() as session:
        subscription = session.get(EmailSubscription, subscription_id)
        digest = build_digest(
            session,
            subscription,
            beijing(2026, 10, 3, 10, 0),
            beijing(2026, 10, 3, 11, 0),
            now=beijing(2026, 10, 3, 11, 1),
        )
        rendered = render_email(digest)
    assert digest.ready is True
    assert digest.total_messages == 0
    assert digest.active_group_count == 0
    assert [group.state for group in digest.groups] == ["empty"]
    assert "本周期没有消息" in rendered.body_text
    assert "本周期没有消息" in rendered.body_html


def test_digest_counts_only_groups_with_summaries(db):
    start = beijing(2026, 10, 3, 10, 0)
    end = beijing(2026, 10, 3, 11, 0)
    group_a = create_group(db, "10001", "有消息群")
    group_b = create_group(db, "10002", "空群")
    from tests.support import add_message

    add_message(db, group_a, "a-1", "消息", start + timedelta(minutes=5))
    add_summary(
        db,
        group_a,
        start,
        end,
        short="A群短总结",
        long="A群长总结",
    )
    subscription_id = add_subscription(
        db, group_ids=[group_a, group_b], to=["a@example.com"]
    )
    with db.session() as session:
        subscription = session.get(EmailSubscription, subscription_id)
        digest = build_digest(
            session,
            subscription,
            start,
            end,
            now=end + timedelta(minutes=1),
        )
        rendered = render_email(digest)
    states = {group.group_id: group.state for group in digest.groups}
    assert states == {group_a: "summary", group_b: "empty"}
    assert digest.total_messages == 1
    assert digest.active_group_count == 1
    assert "A群短总结" in rendered.body_text
    assert "本周期无消息" in rendered.body_text


def test_pending_summary_holds_digest_within_grace_window(db):
    start = beijing(2026, 10, 3, 10, 0)
    end = beijing(2026, 10, 3, 11, 0)
    group_id = create_group(db)
    from tests.support import add_message

    add_message(db, group_id, "a-1", "消息", start + timedelta(minutes=5))
    subscription_id = add_subscription(db, group_ids=[group_id], to=["a@example.com"])
    with db.session() as session:
        subscription = session.get(EmailSubscription, subscription_id)
        digest = build_digest(
            session,
            subscription,
            start,
            end,
            now=end + timedelta(minutes=5),
        )
    assert digest.ready is False
    assert [group.state for group in digest.groups] == ["pending"]


def test_send_failed_retry_after_is_preserved():
    error = SendFailed("429", retry_after=42.0)
    assert error.retry_after == 42.0


def test_email_rendering_uses_account_timezone():
    digest = _bare_digest(timezone="America/New_York")
    rendered = render_email(digest)
    assert "2026-10-02 22:00-22:59" in rendered.body_text
    assert "2026-10-02 22:00" in build_subject(digest)
