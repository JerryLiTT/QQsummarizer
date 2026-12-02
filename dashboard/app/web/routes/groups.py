from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

from app.cloud_client import CloudError
from app.cloud_sync import CloudSync
from app.core.exceptions import ValidationError
from app.core.timezone import Period, as_local, now_utc, period_for, previous_period
from app.database.models import (
    FocusCategory,
    FocusKeyword,
    FocusRule,
    Group,
    Message,
    Summary,
    SummaryTask,
)
from app.database.repositories import groups as group_repo
from app.database.repositories import messages as message_repo
from app.database.repositories import prompts as prompt_repo
from app.database.repositories import summaries as summary_repo
from app.dependencies import AdminUser, CsrfForm, CurrentUser, ServicesDep, SessionDep
from app.summarization.prompt_templates import DEFAULT_GROUP_PROMPT, QUICK_OPTIONS
from app.web import forms
from app.web.utils import (
    audit,
    page_number,
    page_size,
    page_window,
    parse_local_period,
    redirect,
    render,
)

router = APIRouter()


def _display_period(group: Group, *, cloud: bool) -> Period:
    now = now_utc()
    if cloud:
        end = now.replace(second=0, microsecond=0)
        return Period(end - timedelta(minutes=group.summary_period_minutes), end)
    return period_for(now, group.summary_period_minutes)


def _load_group(session, group_pk: int) -> Group:
    group = group_repo.get_group(session, group_pk)
    if group is None:
        raise HTTPException(status_code=404, detail="群不存在")
    return group


@router.get("/groups")
async def group_list(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    cloud_mode = getattr(services, "cloud_sync", None) is not None
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    groups = group_repo.list_groups(session)
    total = len(groups)
    current, pages, offset = page_window(total, page, size)
    groups = groups[offset : offset + size]
    rows = []
    for group in groups:
        current_period = _display_period(group, cloud=cloud_mode)
        pending = (
            select(func.count())
            .select_from(SummaryTask)
            .where(
                SummaryTask.group_id == group.group_id,
                SummaryTask.status.in_(["queued", "running", "retrying"]),
            )
        )
        if cloud_mode:
            pending = pending.where(SummaryTask.cloud_job_id.is_not(None))
        rows.append(
            {
                "group": group,
                "messages_total": int(
                    session.scalar(
                        select(func.count())
                        .select_from(Message)
                        .where(Message.group_id == group.group_id)
                    )
                    or 0
                ),
                "messages_period": message_repo.count_period_messages(
                    session,
                    group.group_id,
                    current_period.start,
                    current_period.end,
                    include_self=group.include_self_messages,
                ),
                "pending_tasks": int(session.scalar(pending) or 0),
                "last_summary_at": session.scalar(
                    select(func.max(Summary.created_at)).where(
                        Summary.group_id == group.group_id
                    )
                ),
            }
        )
    return render(
        request,
        "groups/list.html",
        user,
        {
            "rows": rows,
            "page": current,
            "pages": pages,
            "total": total,
            "default_period": None,
            "all_groups": [row["group"] for row in rows],
            "cloud_mode": cloud_mode,
            "cloud_status": CloudSync.status(session) if cloud_mode else {},
        },
    )


@router.post("/groups")
async def group_create(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    cloud_mode = getattr(services, "cloud_sync", None) is not None
    try:
        group_id = forms.required_text(form, "group_id", "群号", max_length=32)
        if not group_id.isdigit():
            raise ValidationError("群号必须是数字")
        if group_repo.get_group_by_qq(session, group_id) is not None:
            raise ValidationError("该群已存在")
        name = forms.text(form, "group_name", "群名称", default=group_id, max_length=255)
        from app.services.config_service import ConfigService

        default_period = ConfigService(session).get_int("default_summary_period")
        group = Group(
            group_id=group_id,
            group_name=name,
            enabled=True,
            summary_enabled=not cloud_mode,
            summary_period_minutes=default_period,
            priority=100,
        )
        if cloud_mode:
            group.qq_send_enabled = False
            group.allow_email = False
        session.add(group)
        session.flush()
        if group.summary_enabled:
            prompt_repo.save_version(
                session,
                group_id,
                DEFAULT_GROUP_PROMPT,
                template_name="默认模板",
                created_by=user.username,
            )
        audit(
            session,
            user,
            "group_create",
            object_type="group",
            object_id=group.group_id,
            details={"group_id": group.group_id, "group_name": name},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/groups", err=str(exc))
    message = "群已添加，请确认群设置" if cloud_mode else "群已添加，请确认群设置和 Prompt"
    return redirect(f"/groups/{group.id}", msg=message)


@router.get("/groups/{group_pk}")
async def group_detail(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    group = _load_group(session, group_pk)
    cloud_mode = getattr(services, "cloud_sync", None) is not None
    current_period = _display_period(group, cloud=cloud_mode)
    previous = current_period if cloud_mode else previous_period(
        current_period, group.summary_period_minutes
    )
    default_start = max(previous.start, previous.end - timedelta(days=31)) if cloud_mode else previous.start
    current_version = None if cloud_mode else prompt_repo.current_version(session, group.group_id)
    versions = [] if cloud_mode else prompt_repo.list_versions(session, group.group_id)
    last_summary = session.scalar(
        select(Summary)
        .where(Summary.group_id == group.group_id)
        .order_by(Summary.period_start.desc(), Summary.version.desc(), Summary.id.desc())
        .limit(1)
    )
    categories = [] if cloud_mode else prompt_repo.categories(session, group.group_id)
    category_map = {category.id: category.name for category in categories}
    cloud_status = CloudSync.status(session) if cloud_mode else {}
    return render(
        request,
        "groups/detail.html",
        user,
        {
            "group": group,
            "current_version": current_version,
            "versions": versions,
            "categories": categories,
            "category_map": category_map,
            "keywords": [] if cloud_mode else prompt_repo.keywords(session, group.group_id),
            "rules": [] if cloud_mode else prompt_repo.rules(session, group.group_id),
            "current_period": current_period,
            "current_period_count": message_repo.count_period_messages(
                session,
                group.group_id,
                current_period.start,
                current_period.end,
                include_self=group.include_self_messages,
            ),
            "default_start": default_start,
            "default_end": previous.end,
            "last_summary": last_summary,
            "total_messages": int(
                session.scalar(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.group_id == group.group_id)
                )
                or 0
            ),
            "prompt_default": DEFAULT_GROUP_PROMPT,
            "cloud_mode": cloud_mode,
            "cloud_status": cloud_status,
            "cloud_rule": group.cloud_rule_json or cloud_status.get("defaults", {}),
        },
    )


@router.post("/groups/{group_pk}")
async def group_update(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    group = _load_group(session, group_pk)
    cloud_mode = getattr(services, "cloud_sync", None) is not None
    try:
        old = {
            "enabled": group.enabled,
            "summary_enabled": group.summary_enabled,
            "period": group.summary_period_minutes,
            "priority": group.priority,
            "include_self": group.include_self_messages,
            "qq_send_enabled": group.qq_send_enabled,
            "allow_email": group.allow_email,
        }
        if not cloud_mode:
            group.group_name = forms.required_text(form, "group_name", "群名称", max_length=255)
            group.summary_period_minutes = forms.integer(
                form, "summary_period_minutes", "总结周期",
                default=group.summary_period_minutes, minimum=1, maximum=1440,
            )
            group.priority = forms.integer(
                form, "priority", "优先级", default=group.priority, minimum=0, maximum=9999,
            )
            group.summary_enabled = forms.flag(form, "summary_enabled")
        group.enabled = forms.flag(form, "enabled")
        group.include_self_messages = forms.flag(form, "include_self_messages")
        group.qq_send_enabled = forms.flag(form, "qq_send_enabled")
        group.allow_email = forms.flag(form, "allow_email")
        new = {
            "enabled": group.enabled,
            "summary_enabled": group.summary_enabled,
            "period": group.summary_period_minutes,
            "priority": group.priority,
            "include_self": group.include_self_messages,
            "qq_send_enabled": group.qq_send_enabled,
            "allow_email": group.allow_email,
        }
        audit(
            session,
            user,
            "group_update",
            object_type="group",
            object_id=group.group_id,
            details={"old": old, "new": new},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect(f"/groups/{group_pk}", msg="群设置已保存")


@router.post("/groups/{group_pk}/cloud-rule")
async def group_cloud_rule(
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    group = _load_group(session, group_pk)
    path = f"/groups/{group_pk}"
    cloud = getattr(services, "cloud_sync", None)
    if cloud is None:
        return redirect(path, err="云端总结服务未配置")
    try:
        focus = forms.lines(form, "focus")
        if len(focus) > 30 or any(len(item) > 500 for item in focus):
            raise ValidationError("关注事项最多 30 条，每条最多 500 个字符")
        rule = {
            "enabled": forms.flag(form, "enabled"),
            "interval_minutes": forms.integer(
                form, "interval_minutes", "总结周期",
                default=group.summary_period_minutes, minimum=1, maximum=525_600,
            ),
            "focus": focus,
        }
        if "instructions" in form:
            instructions = forms.text(form, "instructions", "自定义提示词", max_length=2000)
            current = group.cloud_rule_json or CloudSync.status(session).get("defaults", {})
            if instructions != current.get("instructions", ""):
                rule["instructions"] = instructions
        await cloud.set_rule(group.group_id, rule)
        audit(
            session, user, "cloud_group_rule", object_type="group", object_id=group.group_id,
            details={"enabled": rule["enabled"], "interval_minutes": rule["interval_minutes"]},
        )
        session.commit()
    except (ValidationError, CloudError) as exc:
        session.rollback()
        return redirect(path, err=str(exc))
    return redirect(path, msg="云端总结规则已保存")


@router.post("/groups/{group_pk}/prompt")
async def prompt_save(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    try:
        content = forms.required_text(form, "content", "Prompt 内容", max_length=50_000)
        template_name = forms.text(
            form, "template_name", "模板名称", default="", max_length=128
        )
        version = prompt_repo.save_version(
            session,
            group.group_id,
            content,
            template_name=template_name or "自定义",
            created_by=user.username,
        )
        audit(
            session,
            user,
            "prompt_save",
            object_type="prompt_version",
            object_id=version.id,
            details={"group_id": group.group_id, "version": version.version_number},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect(f"/groups/{group_pk}", msg=f"已保存 Prompt v{version.version_number}")


@router.post("/groups/{group_pk}/prompt/default")
async def prompt_default(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    version = prompt_repo.save_version(
        session,
        group.group_id,
        DEFAULT_GROUP_PROMPT,
        template_name="默认模板",
        created_by=user.username,
    )
    audit(
        session,
        user,
        "prompt_save_default",
        object_type="prompt_version",
        object_id=version.id,
        details={"group_id": group.group_id},
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg=f"已恢复默认 Prompt（v{version.version_number}）")


@router.post("/groups/{group_pk}/prompt/{version_id}/current")
async def prompt_use_version(
    request: Request,
    group_pk: int,
    version_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    prompt = prompt_repo.ensure_prompt(session, group.group_id)
    version = prompt_repo.get_version(session, version_id)
    if version is None or version.prompt_id != prompt.id:
        return redirect(f"/groups/{group_pk}", err="Prompt 版本不存在")
    prompt.current_version_id = version.id
    audit(
        session,
        user,
        "prompt_use_version",
        object_type="prompt_version",
        object_id=version.id,
        details={"group_id": group.group_id, "version": version.version_number},
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg=f"已切换到 Prompt v{version.version_number}")


@router.post("/groups/{group_pk}/focus/category")
async def category_add(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    try:
        name = forms.required_text(form, "name", "关注分类", max_length=128)
        sort_order = forms.integer(
            form, "sort_order", "排序", default=0, minimum=0, maximum=9999
        )
        category = FocusCategory(
            group_id=group.group_id, name=name, sort_order=sort_order, enabled=True
        )
        session.add(category)
        session.flush()
        audit(
            session,
            user,
            "focus_category_add",
            object_type="focus_category",
            object_id=category.id,
            details={"group_id": group.group_id, "name": name},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect(f"/groups/{group_pk}", msg="关注分类已添加")


@router.post("/groups/{group_pk}/focus/category/{category_id}/toggle")
async def category_toggle(
    request: Request,
    group_pk: int,
    category_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    category = prompt_repo.get_category(session, category_id)
    if category is None or category.group_id != group.group_id:
        return redirect(f"/groups/{group_pk}", err="关注分类不存在")
    category.enabled = not category.enabled
    audit(
        session,
        user,
        "focus_category_toggle",
        object_type="focus_category",
        object_id=category.id,
        details={"enabled": category.enabled},
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg="关注分类状态已更新")


@router.post("/groups/{group_pk}/focus/category/{category_id}/delete")
async def category_delete(
    request: Request,
    group_pk: int,
    category_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    category = prompt_repo.get_category(session, category_id)
    if category is None or category.group_id != group.group_id:
        return redirect(f"/groups/{group_pk}", err="关注分类不存在")
    name = category.name
    session.delete(category)
    audit(
        session,
        user,
        "focus_category_delete",
        object_type="focus_category",
        object_id=category_id,
        details={"group_id": group.group_id, "name": name},
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg="关注分类已删除")


@router.post("/groups/{group_pk}/focus/keyword")
async def keyword_add(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    try:
        keyword_text = forms.required_text(form, "keyword", "关键词", max_length=255)
        category_id_raw = forms.raw(form, "category_id")
        category_id = None
        if category_id_raw:
            category_id = int(category_id_raw)
            category = prompt_repo.get_category(session, category_id)
            if category is None or category.group_id != group.group_id:
                raise ValidationError("关注分类不存在")
        keyword = FocusKeyword(
            group_id=group.group_id,
            keyword=keyword_text,
            category_id=category_id,
            enabled=True,
        )
        session.add(keyword)
        session.flush()
        audit(
            session,
            user,
            "focus_keyword_add",
            object_type="focus_keyword",
            object_id=keyword.id,
            details={"group_id": group.group_id, "keyword": keyword_text},
        )
        session.commit()
    except (ValidationError, ValueError) as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect(f"/groups/{group_pk}", msg="关键词已添加")


@router.post("/groups/{group_pk}/focus/keyword/{keyword_id}/toggle")
async def keyword_toggle(
    request: Request,
    group_pk: int,
    keyword_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    keyword = prompt_repo.get_keyword(session, keyword_id)
    if keyword is None or keyword.group_id != group.group_id:
        return redirect(f"/groups/{group_pk}", err="关键词不存在")
    keyword.enabled = not keyword.enabled
    audit(
        session,
        user,
        "focus_keyword_toggle",
        object_type="focus_keyword",
        object_id=keyword.id,
        details={"enabled": keyword.enabled},
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg="关键词状态已更新")


@router.post("/groups/{group_pk}/focus/keyword/{keyword_id}/delete")
async def keyword_delete(
    request: Request,
    group_pk: int,
    keyword_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    keyword = prompt_repo.get_keyword(session, keyword_id)
    if keyword is None or keyword.group_id != group.group_id:
        return redirect(f"/groups/{group_pk}", err="关键词不存在")
    audit(
        session,
        user,
        "focus_keyword_delete",
        object_type="focus_keyword",
        object_id=keyword.id,
        details={"group_id": group.group_id, "keyword": keyword.keyword},
    )
    session.delete(keyword)
    session.commit()
    return redirect(f"/groups/{group_pk}", msg="关键词已删除")


@router.post("/groups/{group_pk}/focus/rule")
async def rule_add(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    try:
        rule_text = forms.required_text(form, "rule_text", "关注规则", max_length=4000)
        rule = FocusRule(group_id=group.group_id, rule_text=rule_text, enabled=True)
        session.add(rule)
        session.flush()
        audit(
            session,
            user,
            "focus_rule_add",
            object_type="focus_rule",
            object_id=rule.id,
            details={"group_id": group.group_id},
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect(f"/groups/{group_pk}", msg="关注规则已添加")


@router.post("/groups/{group_pk}/focus/rule/{rule_id}/toggle")
async def rule_toggle(
    request: Request,
    group_pk: int,
    rule_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    rule = prompt_repo.get_rule(session, rule_id)
    if rule is None or rule.group_id != group.group_id:
        return redirect(f"/groups/{group_pk}", err="关注规则不存在")
    rule.enabled = not rule.enabled
    audit(
        session,
        user,
        "focus_rule_toggle",
        object_type="focus_rule",
        object_id=rule.id,
        details={"enabled": rule.enabled},
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg="关注规则状态已更新")


@router.post("/groups/{group_pk}/focus/rule/{rule_id}/delete")
async def rule_delete(
    request: Request,
    group_pk: int,
    rule_id: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    rule = prompt_repo.get_rule(session, rule_id)
    if rule is None or rule.group_id != group.group_id:
        return redirect(f"/groups/{group_pk}", err="关注规则不存在")
    audit(
        session,
        user,
        "focus_rule_delete",
        object_type="focus_rule",
        object_id=rule.id,
        details={"group_id": group.group_id},
    )
    session.delete(rule)
    session.commit()
    return redirect(f"/groups/{group_pk}", msg="关注规则已删除")


@router.post("/groups/{group_pk}/focus/quick")
async def focus_quick(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    option_name = forms.required_text(form, "option", "快捷选项", max_length=64)
    option = QUICK_OPTIONS.get(option_name)
    if option is None:
        return redirect(f"/groups/{group_pk}", err="未知的快捷选项")
    category_name = str(option.get("category") or "")
    category_id = None
    if category_name:
        category = session.scalar(
            select(FocusCategory).where(
                FocusCategory.group_id == group.group_id,
                FocusCategory.name == category_name,
            )
        )
        if category is None:
            category = FocusCategory(
                group_id=group.group_id, name=category_name, sort_order=0, enabled=True
            )
            session.add(category)
            session.flush()
        category_id = category.id
    created_keywords = 0
    for keyword_text in option.get("keywords") or []:
        exists = session.scalar(
            select(FocusKeyword).where(
                FocusKeyword.group_id == group.group_id,
                FocusKeyword.keyword == str(keyword_text),
            )
        )
        if exists is None:
            session.add(
                FocusKeyword(
                    group_id=group.group_id,
                    keyword=str(keyword_text),
                    category_id=category_id,
                    enabled=True,
                )
            )
            created_keywords += 1
    created_rule = False
    rule_text = str(option.get("rule") or "")
    if rule_text:
        exists = session.scalar(
            select(FocusRule).where(
                FocusRule.group_id == group.group_id,
                FocusRule.rule_text == rule_text,
            )
        )
        if exists is None:
            session.add(
                FocusRule(group_id=group.group_id, rule_text=rule_text, enabled=True)
            )
            created_rule = True
    audit(
        session,
        user,
        "focus_quick_apply",
        object_type="group",
        object_id=group.group_id,
        details={
            "option": option_name,
            "keywords": created_keywords,
            "rule": created_rule,
        },
    )
    session.commit()
    return redirect(f"/groups/{group_pk}", msg=f"已应用快捷选项：{option_name}")


@router.post("/groups/{group_pk}/summarize")
async def manual_summary(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    group = _load_group(session, group_pk)
    try:
        start, end = parse_local_period(
            forms.raw(form, "period_start"), forms.raw(form, "period_end")
        )
        cloud = getattr(services, "cloud_sync", None)
        if cloud is not None:
            response = await cloud.job_action(
                "enqueue", group_id=group.group_id,
                start=as_local(start).isoformat(), end=as_local(end).isoformat(),
            )
            cloud_id = (response.get("job") or {}).get("id", "")
            audit(
                session, user, "cloud_summary_enqueue", object_type="cloud_summary_task",
                object_id=cloud_id,
                details={"group_id": group.group_id, "start": start.isoformat(), "end": end.isoformat()},
            )
            session.commit()
            return redirect("/tasks", msg="云端已接受手动总结请求")
        provider = forms.raw(form, "provider")
        if provider not in ("", "auto", "deepseek", "doubao"):
            provider = ""
        current_version = prompt_repo.current_version(session, group.group_id)
        max_retries = 2
        try:
            from app.services.config_service import ConfigService

            max_retries = ConfigService(session).get_int("summary_max_retries")
        except Exception:
            pass
        task = summary_repo.create_manual_task(
            session,
            group=group,
            period_start=start,
            period_end=end,
            prompt_version_id=current_version.id if current_version else None,
            requested_by=user.username,
            max_retries=max_retries,
        )
        task.ai_provider = "" if provider in ("", "auto") else provider
        audit(
            session,
            user,
            "summary_manual_enqueue",
            object_type="summary_task",
            object_id=task.id,
            details={
                "group_id": group.group_id,
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "provider": provider or "auto",
            },
        )
        session.commit()
    except (ValidationError, CloudError) as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect("/tasks", msg=f"已创建手动总结任务 #{task.id}")
