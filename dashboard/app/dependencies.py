from __future__ import annotations

import hmac
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.core.security import SessionData
from app.database.models import User
from app.database.repositories import system as system_repo
from app.lifespan import Services


class LoginRequired(Exception):
    def __init__(self, next_url: str = "/") -> None:
        self.next_url = next_url


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    role: str
    csrf_token: str
    session: SessionData

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def get_services(request: Request) -> Services:
    services = getattr(request.app.state, "services", None)
    if services is None:
        raise HTTPException(status_code=503, detail="应用尚未完成启动")
    return services


def get_session(services: Annotated[Services, Depends(get_services)]) -> Iterator[Session]:
    with services.db.session() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]
ServicesDep = Annotated[Services, Depends(get_services)]


def get_optional_user(
    request: Request,
    services: ServicesDep,
    session: SessionDep,
) -> AuthUser | None:
    token = request.cookies.get(services.settings.session_cookie_name)
    data = services.sessions.verify(token)
    if data is None:
        return None
    user: User | None = system_repo.get_user(session, data.user_id)
    if user is None or not user.enabled:
        return None
    if user.session_version != data.session_version:
        return None
    return AuthUser(
        id=user.id,
        username=user.username,
        role=user.role,
        csrf_token=data.csrf_token,
        session=data,
    )


OptionalUser = Annotated[AuthUser | None, Depends(get_optional_user)]


def require_user(request: Request, user: OptionalUser) -> AuthUser:
    if user is None:
        next_url = request.url.path
        if request.url.query:
            next_url = f"{next_url}?{request.url.query}"
        raise LoginRequired(next_url)
    return user


def require_admin(user: Annotated[AuthUser, Depends(require_user)]) -> AuthUser:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


CurrentUser = Annotated[AuthUser, Depends(require_user)]
AdminUser = Annotated[AuthUser, Depends(require_admin)]


async def csrf_form(request: Request, user: CurrentUser) -> FormData:
    form = await request.form()
    token = str(form.get("csrf_token") or request.headers.get("x-csrf-token") or "")
    if not hmac.compare_digest(token, user.csrf_token):
        raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新页面后重试")
    return form


CsrfForm = Annotated[FormData, Depends(csrf_form)]
