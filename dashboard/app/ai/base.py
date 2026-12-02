from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass
class ProviderConfig:
    url: str
    selectors: dict[str, Any] = field(default_factory=dict)
    page_timeout_ms: int = 60_000
    reply_timeout_ms: int = 240_000
    stable_seconds: float = 3.0
    headless: bool = True


@dataclass
class AIResult:
    text: str
    provider: str
    duration_seconds: float


@dataclass
class ProviderState:
    status: str = "unknown"  # unknown | ok | needs_login | error
    last_error: str = ""
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_checked_at: datetime | None = None
    checked_url: str = ""


class WebProvider(Protocol):
    name: str
    display_name: str

    async def complete(self, prompt: str, cfg: ProviderConfig, pool: Any) -> str: ...

    async def check_login(self, cfg: ProviderConfig, pool: Any) -> bool: ...
