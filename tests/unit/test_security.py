from __future__ import annotations

from app.core.security import (
    LoginThrottle,
    SessionSigner,
    generate_password,
    hash_password,
    load_or_create_key,
    verify_password,
)


def test_password_hash_roundtrip_and_salt():
    encoded = hash_password("correct horse battery staple")
    assert encoded.startswith("scrypt$")
    assert verify_password("correct horse battery staple", encoded) is True
    assert verify_password("wrong", encoded) is False
    assert hash_password("same") != hash_password("same")


def test_malformed_password_hash_is_rejected():
    assert verify_password("x", "not-a-hash") is False
    assert verify_password("x", "") is False


def test_generated_password_length_and_alphabet():
    password = generate_password(24)
    assert len(password) == 24
    assert not any(character in password for character in "0O1lI")


def test_session_token_verifies_and_rejects_tampering(tmp_path):
    signer = SessionSigner(load_or_create_key(tmp_path / "secret.key"), 12)
    token, data = signer.issue(
        user_id=7, username="admin", role="admin", session_version=3
    )
    verified = signer.verify(token)
    assert verified is not None
    assert verified.user_id == 7
    assert verified.username == "admin"
    assert verified.csrf_token == data.csrf_token
    assert signer.verify(token + "x") is None
    assert signer.verify("garbage") is None
    assert signer.verify(None) is None


def test_session_key_is_persisted(tmp_path):
    path = tmp_path / "nested" / "secret.key"
    first = load_or_create_key(path)
    second = load_or_create_key(path)
    assert first == second
    assert len(first) == 32


def test_session_key_bytes_are_not_stripped(tmp_path):
    path = tmp_path / "secret.key"
    key = b"\n" + bytes(range(31))
    path.write_bytes(key)
    assert load_or_create_key(path) == key


def test_login_throttle_locks_after_repeated_failures():
    throttle = LoginThrottle(max_failures=3, lock_seconds=300)
    key = "127.0.0.1:admin"
    assert throttle.is_locked(key) is False
    for _ in range(3):
        throttle.record_failure(key)
    assert throttle.is_locked(key) is True
    throttle.reset(key)
    assert throttle.is_locked(key) is False
