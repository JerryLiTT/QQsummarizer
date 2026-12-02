from __future__ import annotations

import re

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from app.core.exceptions import ValidationError
from app.core.security import hash_password
from app.database.models import User
from app.database.repositories import system as system_repo
from app.dependencies import AdminUser, CsrfForm, ServicesDep, SessionDep
from app.web import forms
from app.web.utils import audit, redirect, render

router = APIRouter()

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")
ROLES = {"admin", "readonly"}


def _other_enabled_admin_exists(session, user_id: int) -> bool:
    count = session.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.id != user_id,
            User.role == "admin",
            User.enabled.is_(True),
        )
    )
    return int(count or 0) > 0


@router.get("/users")
async def users_page(
    request: Request,
    session: SessionDep,
    user: AdminUser,
):
    return render(
        request,
        "users/list.html",
        user,
        {"rows": system_repo.list_users(session)},
    )


@router.post("/users")
async def user_create(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    try:
        username = forms.required_text(form, "username", "用户名", max_length=64)
        if not USERNAME_RE.match(username):
            raise ValidationError("用户名只能包含字母、数字、下划线、点和短横线，长度 3-64")
        if system_repo.get_user_by_name(session, username) is not None:
            raise ValidationError("用户名已存在")
        password = forms.raw(form, "password")
        if len(password) < 10:
            raise ValidationError("密码长度至少 10 位")
        role = forms.raw(form, "role") or "readonly"
        if role not in ROLES:
            raise ValidationError("无效的角色")
        new_user = User(
            username=username,
            password_hash=hash_password(password),
            role=role,
            enabled=True,
        )
        session.add(new_user)
        session.flush()
        audit(
            session,
            user,
            "user_create",
            object_type="user",
            object_id=new_user.id,
            details={"username": username, "role": role},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/users", err=str(exc))
    return redirect("/users", msg="用户已创建")


@router.post("/users/{user_id}")
async def user_update(
    request: Request,
    user_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    target = system_repo.get_user(session, user_id)
    if target is None:
        return redirect("/users", err="用户不存在")
    try:
        role = forms.raw(form, "role") or target.role
        if role not in ROLES:
            raise ValidationError("无效的角色")
        enabled = forms.flag(form, "enabled")
        if target.id == user.id and not enabled:
            raise ValidationError("不能停用当前登录账号")
        was_enabled_admin = target.role == "admin" and target.enabled
        will_be_enabled_admin = role == "admin" and enabled
        if was_enabled_admin and not will_be_enabled_admin:
            if not _other_enabled_admin_exists(session, target.id):
                raise ValidationError("必须至少保留一个启用的管理员账号")
        old = {"role": target.role, "enabled": target.enabled}
        target.role = role
        target.enabled = enabled
        if old["role"] != role or old["enabled"] != enabled:
            target.session_version += 1
        audit(
            session,
            user,
            "user_update",
            object_type="user",
            object_id=target.id,
            details={
                "username": target.username,
                "old": old,
                "new": {"role": target.role, "enabled": target.enabled},
            },
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/users", err=str(exc))
    return redirect("/users", msg="用户信息已更新，相关会话已失效")


@router.post("/users/{user_id}/password")
async def user_password(
    request: Request,
    user_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    target = system_repo.get_user(session, user_id)
    if target is None:
        return redirect("/users", err="用户不存在")
    password = forms.raw(form, "password")
    if len(password) < 10:
        return redirect("/users", err="密码长度至少 10 位")
    target.password_hash = hash_password(password)
    target.session_version += 1
    audit(
        session,
        user,
        "user_password_reset",
        object_type="user",
        object_id=target.id,
        details={"username": target.username, "self": target.id == user.id},
    )
    session.commit()
    if target.id == user.id:
        response = redirect("/login", msg="密码已修改，请使用新密码重新登录")
        response.delete_cookie(
            services.settings.session_cookie_name, path="/"
        )
        return response
    return redirect("/users", msg="密码已重置，该用户的所有会话已失效")


@router.post("/users/{user_id}/toggle")
async def user_toggle(
    request: Request,
    user_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    target = system_repo.get_user(session, user_id)
    if target is None:
        return redirect("/users", err="用户不存在")
    if target.id == user.id:
        return redirect("/users", err="不能停用当前登录账号")
    if target.role == "admin" and target.enabled:
        if not _other_enabled_admin_exists(session, target.id):
            return redirect("/users", err="必须至少保留一个启用的管理员账号")
    target.enabled = not target.enabled
    target.session_version += 1
    audit(
        session,
        user,
        "user_toggle",
        object_type="user",
        object_id=target.id,
        details={"username": target.username, "enabled": target.enabled},
    )
    session.commit()
    return redirect("/users", msg="用户状态已更新")
