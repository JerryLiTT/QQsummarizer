from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.repositories import system as system_repo

GB = 1024**3
MB = 1024**2
MEDIA_ATTACHMENT_LABELS = {"image": "图片", "video": "视频", "voice": "语音", "file": "群文件"}
DEFAULT_MEDIA_AUTO_TYPES = {"image": True, "video": True, "voice": False, "file": True}

DEFAULT_EMAIL_SUBJECT_TEMPLATE = (
    "【QQ群总结】{total_messages}条消息｜{active_group_count}个有消息的群｜"
    "{period_start}-{period_end}"
)

DEFAULT_BODY_CONFIG: dict[str, Any] = {
    "show_short_summary": True,
    "show_long_summary": True,
    "show_focus_points": True,
    "show_media": True,
    "show_senders": True,
    "show_message_count": True,
    "show_period": True,
    "heading_size": 20,
    "font_size": 14,
    "divider": True,
    "paragraph_spacing": 12,
}

# key: (default value, description)
DEFAULT_CONFIG: dict[str, tuple[Any, str]] = {
    "default_timezone": ("Asia/Shanghai", "新建邮件账号默认显示时区"),
    "default_summary_period": (60, "新群默认总结周期（分钟）"),
    "summary_max_retries": (2, "总结任务额外重试次数"),
    "max_browser_pages": (4, "AI 网页最大并发页面数"),
    "deepseek_max_retries": (2, "DeepSeek 额外重试次数"),
    "doubao_max_retries": (2, "豆包额外重试次数"),
    "qq_max_retries": (3, "QQ 发送额外重试次数"),
    "email_max_retries": (3, "Email 发送额外重试次数"),
    "qq_global_enabled": (True, "全局 QQ 总结发送开关"),
    "email_global_enabled": (True, "全局 Email 发送开关"),
    "qq_message_max_length": (1500, "QQ 单条消息最大字符数"),
    "qq_default_recipient": ("", "默认 QQ 总结接收人 QQ 号"),
    "admin_qq": ("", "管理员通知 QQ 号"),
    "notify_failures": (True, "失败时通过 QQ 通知管理员"),
    "media_quota_bytes": (180 * GB, "媒体目录配额（字节）"),
    "media_cleanup_trigger_ratio": (0.9, "媒体清理触发比例"),
    "media_cleanup_target_ratio": (0.8, "媒体清理目标比例"),
    "media_max_file_bytes": (100 * MB, "单个媒体下载上限（字节）"),
    "media_auto_download_types": (DEFAULT_MEDIA_AUTO_TYPES, "自动缓存的附件类型"),
    **{f"media_auto_download_{kind}": ({}, f"{label}的自动缓存设置")
       for kind, label in MEDIA_ATTACHMENT_LABELS.items()},
    "media_retention_months": (2, "媒体保留月数"),
    "message_retention_months": (2, "普通消息保留月数"),
    "message_backfill_enabled": (True, "自动补采 NapCat 历史消息（默认开启）"),
    "message_backfill_interval_minutes": (5, "历史补采间隔（分钟）"),
    "message_backfill_lookback_hours": (72, "历史补采最多回溯小时数"),
    "task_retention_months": (6, "任务与发送记录保留月数"),
    "log_retention_months": (6, "日志保留月数"),
    "disk_min_free_bytes": (5 * GB, "系统盘最低剩余空间（字节）"),
    "ai_page_timeout_seconds": (60, "AI 页面加载超时秒数"),
    "ai_reply_timeout_seconds": (240, "AI 回复等待超时秒数"),
    "ai_reply_stable_seconds": (3, "AI 回复稳定判定秒数"),
    "ai_headless": (
        False,
        "AI 浏览器使用无头模式（DeepSeek 等站点会拒绝无头访问，建议关闭）",
    ),
    "deepseek_url": ("https://chat.deepseek.com/", "DeepSeek 网页地址"),
    "doubao_url": ("https://www.doubao.com/chat/", "豆包网页地址"),
    "deepseek_selectors": ({}, "DeepSeek DOM 选择器覆盖"),
    "doubao_selectors": ({}, "豆包 DOM 选择器覆盖"),
    "summary_backfill_days": (7, "停机后最多补建周期天数"),
    "summary_short_target_chars": (100, "短总结目标字数"),
    "summary_long_max_chars": (3000, "长总结最大字数"),
    "email_subject_template": (
        DEFAULT_EMAIL_SUBJECT_TEMPLATE,
        "默认邮件主题模板",
    ),
    "email_body_config": (DEFAULT_BODY_CONFIG, "默认邮件正文显示设置"),
    "email_digest_period_minutes": (60, "自动邮件汇总周期（分钟）"),
    "email_wait_for_summaries": (True, "有总结未完成时等待其完成后再发邮件"),
    "email_pending_grace_minutes": (30, "等待总结完成的最长分钟数，超时后按失败状态发送"),
    "email_retry_uncertain": (True, "Graph 结果不确定时是否继续重试（可能产生重复邮件）"),
    "email_backfill_periods": (24, "停机后最多补发的自动邮件周期数"),
    "scheduler_enabled": (True, "自动调度开关"),
    "last_retention_run": ("", "上次数据清理时间（内部）"),
}


class ConfigService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def seed_defaults(self) -> None:
        existing = system_repo.all_config(self.session)
        for key, (value, description) in DEFAULT_CONFIG.items():
            if key not in existing:
                system_repo.set_config(self.session, key, value, description)

    def get(self, key: str, default: Any = None) -> Any:
        value = system_repo.get_config(self.session, key)
        if value is not None:
            return value
        configured_default = DEFAULT_CONFIG.get(key)
        if configured_default is not None:
            return configured_default[0]
        return default

    def get_int(self, key: str) -> int:
        return int(self.get(key))

    def get_float(self, key: str) -> float:
        return float(self.get(key))

    def get_bool(self, key: str) -> bool:
        return bool(self.get(key))

    def get_str(self, key: str) -> str:
        value = self.get(key)
        return "" if value is None else str(value)

    def media_auto_download_types(self) -> dict[str, bool]:
        value = self.get("media_auto_download_types")
        saved = value if isinstance(value, dict) else {}
        return {kind: saved[kind] if type(saved.get(kind)) is bool else default
                for kind, default in DEFAULT_MEDIA_AUTO_TYPES.items()}

    def media_download_policy(self, kind: str) -> tuple[bool, int]:
        saved = self.get(f"media_auto_download_{kind}")
        if isinstance(saved, dict):
            enabled, limit = saved.get("enabled"), saved.get("max_bytes")
            if type(enabled) is bool and type(limit) is int and 0 <= limit < 2**63:
                return enabled, limit
        return self.media_auto_download_types().get(kind, True), self.get_int("media_max_file_bytes")

    def all_public(self) -> dict[str, Any]:
        values = {key: default for key, (default, _) in DEFAULT_CONFIG.items()}
        values.update(system_repo.all_config(self.session))
        return values

    def update(self, values: dict[str, Any]) -> dict[str, Any]:
        unknown = [key for key in values if key not in DEFAULT_CONFIG]
        if unknown:
            raise ValueError(f"未知配置项: {', '.join(sorted(unknown))}")
        for key, value in values.items():
            system_repo.set_config(
                self.session, key, value, DEFAULT_CONFIG[key][1]
            )
        return self.all_public()

    def suggestion(self, key: str) -> tuple[Any, str]:
        return DEFAULT_CONFIG.get(key, (None, ""))
