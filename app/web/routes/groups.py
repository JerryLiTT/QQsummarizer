from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

from app.core.exceptions import ValidationError
from app.core.timezone import hhmm_to_minutes, minutes_to_hhmm, now_utc, window_for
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
from app.services.config_service import ConfigService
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


def _load_group(session, group_pk: int) -> Group:
    group = group_repo.get_group(session, group_pk)
    if group is None:
        raise HTTPException(status_code=404, detail="群不存在")
    return group


def _group_first(group: Group) -> int:
    try:
        value = int(group.daily_first_minutes or 0)
    except (TypeError, ValueError):
        value = 0
    return max(0, min(value, 1439))


@router.get("/groups")
async def group_list(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    page = page_number(request.query_params.get("page"))
    size = page_size(request.query_params.get("size"), default=50)
    groups = group_repo.list_groups(session)
    total = len(groups)
    current, pages, offset = page_window(total, page, size)
    groups = groups[offset : offset + size]
    rows = []
    now = now_utc()
    for group in groups:
        current_period = window_for(
            now, group.summary_period_minutes, _group_first(group)
        )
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
                "pending_tasks": int(
                    session.scalar(
                        select(func.count())
                        .select_from(SummaryTask)
                        .where(
                            SummaryTask.group_id == group.group_id,
                            SummaryTask.status.in_(["queued", "running"]),
                        )
                    )
                    or 0
                ),
                "last_summary_at": session.scalar(
                    select(func.max(Summary.created_at)).where(
                        Summary.group_id == group.group_id
                    )
                ),
            }
        )
    config = ConfigService(session)
    return render(
        request,
        "groups/list.html",
        user,
        {
            "rows": rows,
            "page": current,
            "pages": pages,
            "total": total,
            "default_period": config.get_int("default_summary_period"),
            "default_first_time": config.get_str("default_daily_first_time") or "00:00",
            "all_groups": [row["group"] for row in rows],
        },
    )


@router.post("/groups/schedule/save")
async def schedule_save(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    config = ConfigService(session)
    try:
        period = forms.integer(
            form,
            "default_summary_period",
            "总结间隔",
            default=config.get_int("default_summary_period"),
            minimum=1,
            maximum=1440,
        )
        current_first = config.get_str("default_daily_first_time") or "00:00"
        try:
            default_minutes = hhmm_to_minutes(current_first)
        except ValueError:
            default_minutes = 0
        daily_first = forms.time_of_day(
            form,
            "default_daily_first_time",
            "每日第一次总结时间",
            default_minutes=default_minutes,
        )
        config.update(
            {
                "default_summary_period": period,
                "default_daily_first_time": minutes_to_hhmm(daily_first),
            }
        )
        audit(
            session,
            user,
            "schedule_global_save",
            object_type="system_config",
            details={
                "default_summary_period": period,
                "default_daily_first_time": minutes_to_hhmm(daily_first),
            },
        )
        session.commit()
    except ValidationError as exc:
        session.rollback()
        return redirect("/groups", err=str(exc))
    return redirect("/groups", msg="全局总结节奏已保存")


@router.post("/groups/schedule")
async def schedule_apply(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    config = ConfigService(session)
    period = config.get_int("default_summary_period")
    try:
        first = hhmm_to_minutes(config.get_str("default_daily_first_time") or "00:00")
    except ValueError as exc:
        session.rollback()
        return redirect("/groups", err="全局每日首次总结时间格式应为 HH:MM")
    groups = group_repo.list_groups(session)
    for group in groups:
        group.summary_period_minutes = period
        group.daily_first_minutes = first
    audit(
        session,
        user,
        "schedule_apply_all",
        object_type="group",
        details={
            "default_summary_period": period,
            "default_daily_first_time": minutes_to_hhmm(first),
            "affected_groups": len(groups),
        },
    )
    session.commit()
    return redirect(
        "/groups",
        msg=f"已把全局总结节奏应用到 {len(groups)} 个群（间隔 {period} 分钟，"
        f"每日首次 {minutes_to_hhmm(first)}）",
    )


@router.post("/groups")
async def group_create(
    request: Request,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
    services: ServicesDep,
):
    try:
        group_id = forms.required_text(form, "group_id", "群号", max_length=32)
        if not group_id.isdigit():
            raise ValidationError("群号必须是数字")
        if group_repo.get_group_by_qq(session, group_id) is not None:
            raise ValidationError("该群已存在")
        name = forms.text(form, "group_name", "群名称", default=group_id, max_length=255)
        config = ConfigService(session)
        default_period = config.get_int("default_summary_period")
        try:
            default_first = hhmm_to_minutes(
                config.get_str("default_daily_first_time") or "00:00"
            )
        except ValueError:
            default_first = 0
        group = Group(
            group_id=group_id,
            group_name=name,
            enabled=True,
            summary_enabled=True,
            summary_period_minutes=default_period,
            daily_first_minutes=default_first,
            priority=100,
        )
        session.add(group)
        session.flush()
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
    return redirect(f"/groups/{group.id}", msg="群已添加，请确认群设置和 Prompt")


@router.get("/groups/{group_pk}")
async def group_detail(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: CurrentUser,
    services: ServicesDep,
):
    group = _load_group(session, group_pk)
    first = _group_first(group)
    current_period = window_for(now_utc(), group.summary_period_minutes, first)
    previous = window_for(
        current_period.start - timedelta(seconds=1), group.summary_period_minutes, first
    )
    prompt = prompt_repo.get_prompt(session, group.group_id)
    current_version = prompt_repo.current_version(session, group.group_id)
    versions = prompt_repo.list_versions(session, group.group_id)
    last_summary = session.scalar(
        select(Summary)
        .where(Summary.group_id == group.group_id)
        .order_by(Summary.period_start.desc(), Summary.version.desc(), Summary.id.desc())
        .limit(1)
    )
    categories = prompt_repo.categories(session, group.group_id)
    category_map = {category.id: category.name for category in categories}
    return render(
        request,
        "groups/detail.html",
        user,
        {
            "group": group,
            "prompt": prompt,
            "current_version": current_version,
            "versions": versions,
            "categories": categories,
            "category_map": category_map,
            "keywords": prompt_repo.keywords(session, group.group_id),
            "rules": prompt_repo.rules(session, group.group_id),
            "current_period": current_period,
            "current_period_count": message_repo.count_period_messages(
                session,
                group.group_id,
                current_period.start,
                current_period.end,
                include_self=group.include_self_messages,
            ),
            "default_start": previous.start,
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
        },
    )


@router.post("/groups/{group_pk}")
async def group_update(
    request: Request,
    group_pk: int,
    session: SessionDep,
    user: AdminUser,
    form: CsrfForm,
):
    group = _load_group(session, group_pk)
    try:
        name = forms.required_text(form, "group_name", "群名称", max_length=255)
        period = forms.integer(
            form,
            "summary_period_minutes",
            "总结周期",
            default=group.summary_period_minutes,
            minimum=1,
            maximum=1440,
        )
        daily_first = forms.time_of_day(
            form,
            "daily_first_time",
            "每日第一次总结时间",
            default_minutes=_group_first(group),
        )
        priority = forms.integer(
            form,
            "priority",
            "优先级",
            default=group.priority,
            minimum=0,
            maximum=9999,
        )
        old = {
            "enabled": group.enabled,
            "summary_enabled": group.summary_enabled,
            "period": group.summary_period_minutes,
            "daily_first": _group_first(group),
            "priority": group.priority,
            "include_self": group.include_self_messages,
            "qq_send_enabled": group.qq_send_enabled,
            "allow_email": group.allow_email,
        }
        group.group_name = name
        group.summary_period_minutes = period
        group.daily_first_minutes = daily_first
        group.priority = priority
        group.enabled = forms.flag(form, "enabled")
        group.summary_enabled = forms.flag(form, "summary_enabled")
        group.include_self_messages = forms.flag(form, "include_self_messages")
        group.qq_send_enabled = forms.flag(form, "qq_send_enabled")
        group.allow_email = forms.flag(form, "allow_email")
        new = {
            "enabled": group.enabled,
            "summary_enabled": group.summary_enabled,
            "period": group.summary_period_minutes,
            "daily_first": group.daily_first_minutes,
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
    except ValidationError as exc:
        session.rollback()
        return redirect(f"/groups/{group_pk}", err=str(exc))
    return redirect("/tasks", msg=f"已创建手动总结任务 #{task.id}")
