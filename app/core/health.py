from __future__ import annotations

from typing import Any

from app.core.timezone import now_utc


def public_health() -> dict[str, Any]:
    """Minimal unauthenticated probe that exposes no operational details."""
    return {"status": "ok", "time": now_utc().isoformat() + "Z"}


def component_health(
    *,
    database_ok: bool,
    napcat_connected: bool,
    scheduler_running: bool,
    browser_available: bool,
) -> dict[str, Any]:
    components = {
        "database": database_ok,
        "napcat": napcat_connected,
        "scheduler": scheduler_running,
        "browser": browser_available,
    }
    status = "ok" if all(components.values()) else "degraded"
    if not database_ok:
        status = "unhealthy"
    return {"status": status, "components": components, "time": now_utc().isoformat()}
