from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy import select

from app.ai.browser_pool import BrowserPool
from app.ai.provider_manager import ProviderManager
from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError, ValidationError
from app.core.instance_lock import InstanceLock
from app.core.logging import configure_logging
from app.core.security import (
    LoginThrottle,
    SessionSigner,
    generate_password,
    hash_password,
    load_or_create_key,
)
from app.core.timezone import Period, format_period_local, now_utc
from app.database.database import Database
from app.database.models import Group, Summary, SummaryTask, User
from app.database.repositories import system as system_repo
from app.media.downloader import MediaDownloader
from app.media.quota_manager import QuotaManager
from app.messages.backfill import MessageBackfill
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatClient
from app.napcat.connection_manager import ConnectionManager
from app.scheduler.recovery import recover_on_startup
from app.scheduler.scheduler import Scheduler
from app.senders.email.email_sender import EmailSendTaskService
from app.senders.email.graph_client import GraphClient
from app.senders.email.oauth_manager import OAuthManager
from app.senders.qq.qq_sender import QQSendTaskService
from app.services.config_service import ConfigService
from app.services.notifier import AdminNotifier
from app.services.retention_service import RetentionService
from app.summarization.summary_service import SummaryService

logger = logging.getLogger(__name__)

BOOTSTRAP_PASSWORD_FILENAME = "bootstrap_admin_password.txt"


@dataclass
class Services:
    settings: Settings
    db: Database
    napcat: NapCatClient
    notifier: AdminNotifier
    collector: MessageCollector
    connection: ConnectionManager
    browser: BrowserPool
    providers: ProviderManager
    graph: GraphClient
    oauth: OAuthManager
    email: EmailSendTaskService
    qq: QQSendTaskService
    media: MediaDownloader
    quota: QuotaManager
    retention: RetentionService
    summaries: SummaryService
    scheduler: Scheduler
    sessions: SessionSigner
    throttle: LoginThrottle
    lock: InstanceLock
    started_at: datetime

    def bootstrap_password_file(self) -> Path:
        return self.settings.data_dir / BOOTSTRAP_PASSWORD_FILENAME


def _bootstrap_admin(db: Database, settings: Settings) -> None:
    with db.session() as session:
        if system_repo.count_users(session) > 0:
            return
        username = (settings.bootstrap_admin_username or "admin").strip() or "admin"
        configured = settings.bootstrap_admin_password
        generated = configured is None or not configured.get_secret_value().strip()
        password = generate_password(20) if generated else configured.get_secret_value()
        user = User(
            username=username,
            password_hash=hash_password(password),
            role="admin",
            enabled=True,
        )
        session.add(user)
        session.flush()
        system_repo.add_audit(
            session,
            user=None,
            action="bootstrap_admin",
            object_type="user",
            object_id=user.username,
            details={"generated_password": generated},
        )
        if generated:
            path = settings.data_dir / BOOTSTRAP_PASSWORD_FILENAME
            path.write_text(
                "QQSummarizer 初始管理员账号\n"
                f"用户名: {username}\n"
                f"密码: {password}\n\n"
                "首次登录成功后此文件会被自动删除。\n",
                encoding="utf-8",
            )
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            logger.warning(
                "已创建初始管理员 %s，随机密码保存在 %s（不会写入日志）",
                username,
                path,
            )
        else:
            logger.info("已根据环境变量创建初始管理员 %s", username)


async def _startup_login_checks(providers: ProviderManager) -> None:
    await asyncio.sleep(5)
    for name in ("deepseek", "doubao"):
        try:
            await providers.check_login(name)
        except Exception:
            logger.debug("启动时检查 %s 登录状态失败", name, exc_info=True)


async def _message_backfill_loop(db: Database, backfill: MessageBackfill) -> None:
    await asyncio.sleep(10)
    while True:
        interval = 300
        try:
            with db.session() as session:
                config = ConfigService(session)
                enabled = config.get_bool("message_backfill_enabled")
                interval = max(1, config.get_int("message_backfill_interval_minutes")) * 60
                lookback = max(1, config.get_int("message_backfill_lookback_hours"))
            if enabled:
                stats = await backfill.run_once(lookback_hours=lookback)
                if stats.stored:
                    logger.info(
                        "历史补采完成：检查 %s 个群，补入 %s 条消息",
                        stats.groups,
                        stats.stored,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("历史补采循环异常")
        await asyncio.sleep(interval)


def _build_after_summary(services: Services):
    async def after_summary(summary_id: int) -> None:
        with services.db.session() as session:
            summary = session.get(Summary, summary_id)
            if summary is None:
                return
            task = (
                session.get(SummaryTask, summary.summary_task_id)
                if summary.summary_task_id
                else None
            )
            if task is not None and not task.is_auto:
                # Manual regeneration must never auto-send; the admin decides.
                return
            group = session.scalar(
                select(Group).where(Group.group_id == summary.group_id)
            )
            config = ConfigService(session)
            qq_enabled = bool(
                group is not None
                and group.qq_send_enabled
                and config.get_bool("qq_global_enabled")
            )
            group_name = group.group_name if group else summary.group_id
            period_text = format_period_local(
                Period(summary.period_start, summary.period_end)
            )
        if not qq_enabled:
            return
        try:
            services.qq.enqueue_for_summary(summary_id)
        except ConfigurationError as exc:
            logger.warning("总结 %s 未自动发送 QQ: %s", summary_id, exc)
            await services.notifier(
                "【QQ总结未发送】\n\n"
                f"群：{group_name}\n"
                f"周期：{period_text}\n"
                f"原因：{exc}\n\n"
                "总结已保存，可在管理面板手动发送。"
            )
        except ValidationError as exc:
            logger.warning("总结 %s 未自动发送 QQ: %s", summary_id, exc)
            await services.notifier(
                "【QQ总结未发送】\n\n"
                f"群：{group_name}\n"
                f"周期：{period_text}\n"
                f"原因：{exc}\n\n"
                "总结已保存，可在管理面板手动发送。"
            )

    return after_summary


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    settings.ensure_directories()
    level = logging.getLevelName((settings.log_level or "INFO").upper())
    configure_logging(
        settings.log_file, level if isinstance(level, int) else logging.INFO
    )
    logger.info("正在启动 %s（环境 %s）", settings.app_name, settings.environment)

    lock = InstanceLock(settings.data_dir / "qqsummarizer.lock")
    lock.acquire()

    db = Database(settings.database_url)
    services: Services | None = None
    background: list[asyncio.Task[None]] = []
    try:
        db.run_migrations()
        with db.session() as session:
            ConfigService(session).seed_defaults()
        _bootstrap_admin(db, settings)
        recovery = recover_on_startup(db)

        napcat = NapCatClient(
            settings.napcat_api_base,
            settings.napcat_access_token.get_secret_value()
            if settings.napcat_access_token
            else None,
        )
        notifier = AdminNotifier(db, napcat)
        collector = MessageCollector(db, napcat)
        backfill = MessageBackfill(db, napcat, collector)
        connection = ConnectionManager(
            settings.napcat_ws_url,
            napcat,
            collector.handle_event,
            access_token=(
                settings.napcat_access_token.get_secret_value()
                if settings.napcat_access_token
                else None
            ),
        )
        with db.session() as session:
            config = ConfigService(session)
            max_pages = config.get_int("max_browser_pages")
            headless = config.get_bool("ai_headless")
        browser = BrowserPool(
            settings.browser_profiles_dir, max_pages=max_pages, headless=headless
        )
        providers = ProviderManager(db, browser, notifier=notifier)
        graph = GraphClient()
        oauth = OAuthManager(db, settings, graph)
        email = EmailSendTaskService(db, oauth, graph, notifier=notifier)
        qq = QQSendTaskService(db, napcat, notifier=notifier)
        media = MediaDownloader(db, settings.media_dir, napcat)
        quota = QuotaManager(db, settings.media_dir, media)
        retention = RetentionService(
            db, quota=quota, log_dir=settings.log_dir, notifier=notifier
        )
        summaries = SummaryService(db, providers)
        scheduler = Scheduler(
            db,
            providers=providers,
            summaries=summaries,
            qq=qq,
            email=email,
            media=media,
            quota=quota,
            retention=retention,
        )
        services = Services(
            settings=settings,
            db=db,
            napcat=napcat,
            notifier=notifier,
            collector=collector,
            connection=connection,
            browser=browser,
            providers=providers,
            graph=graph,
            oauth=oauth,
            email=email,
            qq=qq,
            media=media,
            quota=quota,
            retention=retention,
            summaries=summaries,
            scheduler=scheduler,
            sessions=SessionSigner(
                load_or_create_key(settings.secret_key_path),
                settings.session_ttl_hours,
            ),
            throttle=LoginThrottle(),
            lock=lock,
            started_at=now_utc(),
        )
        app.state.services = services
        summaries.set_after_summary(_build_after_summary(services))

        try:
            await browser.start()
        except Exception:
            logger.error("AI 浏览器启动失败，自动总结将等待手动恢复")

        if settings.enable_napcat:
            connection.start()
            background.append(
                asyncio.create_task(
                    _message_backfill_loop(db, backfill), name="message-backfill"
                )
            )
        else:
            logger.info("NapCat 连接已在配置中停用")
        if settings.enable_scheduler:
            await scheduler.start()
        else:
            logger.info("调度器已在配置中停用")

        if browser.started:
            background.append(
                asyncio.create_task(
                    _startup_login_checks(providers), name="startup-login-checks"
                )
            )

        logger.info(
            "启动完成：单实例锁已获取，恢复任务 %s 个，监听 %s:%s",
            sum(recovery.values()),
            settings.host,
            settings.port,
        )
        yield
    finally:
        logger.info("正在关闭 QQSummarizer")
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        if services is not None:
            try:
                await services.scheduler.stop()
            except Exception:
                logger.exception("停止调度器失败")
            try:
                await services.connection.stop()
            except Exception:
                logger.exception("停止 NapCat 连接失败")
            try:
                await services.media.close()
            except Exception:
                logger.exception("停止媒体下载器失败")
            try:
                await services.providers.stop()
            except Exception:
                logger.exception("停止 AI Provider 失败")
            try:
                await services.browser.stop()
            except Exception:
                logger.exception("停止浏览器失败")
            try:
                await services.graph.close()
            except Exception:
                logger.exception("关闭 Graph 客户端失败")
            try:
                await services.napcat.close()
            except Exception:
                logger.exception("关闭 NapCat 客户端失败")
        db.dispose()
        lock.release()
        logger.info("QQSummarizer 已停止")


def get_default_settings() -> Settings:
    return get_settings()
