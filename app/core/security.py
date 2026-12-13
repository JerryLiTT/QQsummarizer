from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_KEY_BYTES = 32


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
        f"{_b64encode(salt)}${_b64encode(digest)}"
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = _b64decode(salt_b64)
        expected = _b64decode(digest_b64)
        computed = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
        return hmac.compare_digest(computed, expected)
    except (ValueError, TypeError, MemoryError):
        return False


def new_token(bytes_count: int = 32) -> str:
    return secrets.token_urlsafe(bytes_count)


def generate_password(length: int = 18) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%^&*"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def load_or_create_key(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raw = path.read_bytes()
        # Never strip binary key material: a leading/trailing whitespace byte
        # would silently rotate the session key on restart.
        if len(raw) >= _KEY_BYTES:
            return raw[:_KEY_BYTES]
    key = secrets.token_bytes(_KEY_BYTES)
    path.write_bytes(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


@dataclass(frozen=True)
class SessionData:
    user_id: int
    username: str
    role: str
    csrf_token: str
    session_version: int
    issued_at: int
    expires_at: int


class SessionSigner:
    """HMAC-signed, stateless session tokens carried in an HttpOnly cookie."""

    def __init__(self, key: bytes, ttl_hours: int) -> None:
        self._key = key
        self._ttl_seconds = max(1, ttl_hours) * 3600

    def issue(
        self,
        *,
        user_id: int,
        username: str,
        role: str,
        session_version: int,
        ttl_seconds: int | None = None,
    ) -> tuple[str, SessionData]:
        now = int(time.time())
        ttl = self._ttl_seconds if ttl_seconds is None else max(60, int(ttl_seconds))
        data = SessionData(
            user_id=user_id,
            username=username,
            role=role,
            csrf_token=new_token(24),
            session_version=session_version,
            issued_at=now,
            expires_at=now + ttl,
        )
        payload = {
            "uid": data.user_id,
            "usr": data.username,
            "role": data.role,
            "csrf": data.csrf_token,
            "sv": data.session_version,
            "iat": data.issued_at,
            "exp": data.expires_at,
        }
        token = self._sign(payload)
        return token, data

    def verify(self, token: str | None) -> SessionData | None:
        if not token:
            return None
        try:
            payload_b64, signature = token.split(".", 1)
            expected = hmac.new(
                self._key, payload_b64.encode("ascii"), hashlib.sha256
            ).digest()
            if not hmac.compare_digest(expected, _b64decode(signature)):
                return None
            payload = json.loads(_b64decode(payload_b64))
            data = SessionData(
                user_id=int(payload["uid"]),
                username=str(payload["usr"]),
                role=str(payload["role"]),
                csrf_token=str(payload["csrf"]),
                session_version=int(payload["sv"]),
                issued_at=int(payload["iat"]),
                expires_at=int(payload["exp"]),
            )
            if data.expires_at < int(time.time()):
                return None
            return data
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def _sign(self, payload: dict[str, object]) -> str:
        payload_b64 = _b64encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        signature = hmac.new(
            self._key, payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        return f"{payload_b64}.{_b64encode(signature)}"


class LoginThrottle:
    """Small in-memory brute-force guard for the admin panel."""

    def __init__(self, max_failures: int = 5, lock_seconds: int = 300) -> None:
        self._max_failures = max_failures
        self._lock_seconds = lock_seconds
        self._failures: dict[str, list[float]] = {}

    def is_locked(self, key: str) -> bool:
        now = time.time()
        attempts = [
            ts for ts in self._failures.get(key, []) if now - ts < self._lock_seconds
        ]
        self._failures[key] = attempts
        return len(attempts) >= self._max_failures

    def record_failure(self, key: str) -> None:
        self._failures.setdefault(key, []).append(time.time())

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)
