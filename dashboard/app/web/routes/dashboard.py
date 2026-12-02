from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.dependencies import AdminUser, CurrentUser, ServicesDep, SessionDep
from app.lifespan import Services
from app.services.config_service import ConfigService
from app.services.dashboard_service import dashboard_snapshot
from app.web.utils import render

router = APIRouter()


def _cloud_backfill_status(services: Services, session: Session) -> dict[str, object] | None:
    if not services.settings.cloud_mode:
        return None
    return {
        **jsonable_encoder(services.backfill.status),
        "enabled": services.settings.enable_napcat
        and ConfigService(session).get_bool("message_backfill_enabled"),
    }


@router.get("/")
async def dashboard(
    request: Request,
    services: ServicesDep,
    session: SessionDep,
    user: CurrentUser,
):
    snapshot = dashboard_snapshot(services.db)
    return render(
        request,
        "dashboard.html",
        user,
        {
            "snapshot": snapshot,
            "connection": services.connection.status,
            "message_backfill": _cloud_backfill_status(services, session),
            "provider_status": services.providers.status(),
            "scheduler_status": services.scheduler.status(),
            "quota": services.quota.status(),
            "oauth_status": services.oauth.token_status(),
            "napcat_enabled": services.settings.enable_napcat,
            "scheduler_enabled": services.settings.enable_scheduler,
            "started_at": services.started_at,
        },
    )


@router.get("/api/status")
async def status_api(
    services: ServicesDep,
    session: SessionDep,
    user: AdminUser,
):
    payload = {
        "dashboard": dashboard_snapshot(services.db),
        "napcat": {
            "connected": services.connection.status.connected,
            "self_id": services.connection.status.self_id,
            "connected_at": services.connection.status.connected_at,
            "last_event_at": services.connection.status.last_event_at,
            "last_error": services.connection.status.last_error,
            "reconnect_count": services.connection.status.reconnect_count,
        },
        "scheduler": services.scheduler.status(),
        "providers": services.providers.status(),
        "quota": services.quota.status(),
        "email_oauth": services.oauth.token_status(),
        "started_at": services.started_at,
    }
    backfill = _cloud_backfill_status(services, session)
    if backfill is not None:
        payload["message_backfill"] = backfill
    return JSONResponse(
        jsonable_encoder(payload), media_type="application/json; charset=utf-8"
    )
