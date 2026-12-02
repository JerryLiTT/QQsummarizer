from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from sqlalchemy import select

from app.ai.browser_pool import BrowserPool
from app.ai.provider_manager import ProviderManager
from app.cloud_client import CloudClient, CloudError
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
from app.database.repositories.summaries import seed_read_baseline
from app.media.downloader import MediaDownloader
from app.media.quota_manager import QuotaManager
from app.messages.backfill import MessageBackfill
from app.messages.collector import MessageCollector
from app.napcat.client import NapCatClient
from app.napcat.connection_manager import ConnectionManager
from app.scheduler.recovery import recover_on_startup
from app.scheduler.scheduler import Scheduler
from app.senders.email.cloud_oauth import CloudOAuth
from app.senders.email.email_sender import EmailSendTaskService
from app.senders.email.graph_client import GraphClient
from app.senders.email.oauth_manager import OAuthManager
from app.senders.qq.qq_sender import QQSendTaskService
from app.services.config_service import ConfigService
from app.services.notifier import AdminNotifier
from app.services.retention_service import RetentionService
from app.summarization.summary_service import SummaryService

if TYPE_CHECKING:
    from app.cloud_sync import CloudSync

logger = logging.getLogger(__name__)

BOOTSTRAP_PASSWORD_FILENAME = "bootstrap_admin_password.txt"
_BACKFILL_WAITING_SECONDS = 15
_BACKFILL_PENDING_SECONDS = 1


@dataclass
class Services:
    settings: Settings
    db: Database
    napcat: NapCatClient
    notifier: AdminNotifier
    collector: MessageCollector
    connection: ConnectionManager
    backfill: MessageBackfill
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
    cloud_client: CloudClient | None = None
    cloud_sync: CloudSync | None = None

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


async def _message_backfill_loop(
    db: Database, backfill: MessageBackfill, *, wake: asyncio.Event | None = None,
) -> None:
    interval = 10
    resume_pending = False
    while True:
        continuation_only = resume_pending
        resume_pending = False
        if wake is None:
            await asyncio.sleep(interval)
        else:
            try:
                await asyncio.wait_for(wake.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            # A reconnect during the scan stays signaled for the next pass.
            continuation_only = continuation_only and not wake.is_set()
            wake.clear()
        interval = 300
        try:
            with db.session() as session:
                config = ConfigService(session)
                enabled = config.get_bool("message_backfill_enabled")
                interval = max(1, config.get_int("message_backfill_interval_minutes")) * 60
                lookback = max(1, config.get_int("message_backfill_lookback_hours"))
            if enabled:
                stats = await backfill.run_once(
                    lookback_hours=lookback, continuation_only=continuation_only,
                )
                if wake is not None:
                    if stats.waiting:
                        interval = _BACKFILL_WAITING_SECONDS
                    elif stats.pending:
                        interval = _BACKFILL_PENDING_SECONDS
                        resume_pending = True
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
            if task is not None and task.cloud_job_id is None and not task.is_auto:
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


async def _sync_cloud_summaries(sync: CloudSync) -> None:
    while True:
        await asyncio.sleep(20)
        try:
            await sync.sync()
        except CloudError as error:
            logger.warning("同步云端摘要失败：%s", error)
        except Exception:
            logger.error("同步云端摘要失败")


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
    cloud_client = None
    background: list[asyncio.Task[None]] = []
    try:
        db.run_migrations()
        with db.session() as session:
            config = ConfigService(session)
            config.seed_defaults()
            seed_read_baseline(session)
            if settings.cloud_mode and system_repo.count_users(session) == 0:
                config.update({"qq_global_enabled": False, "email_global_enabled": False})
        _bootstrap_admin(db, settings)
        recovery = recover_on_startup(db)
        cloud_sync = None
        if settings.cloud_mode:
            from app.cloud_sync import CloudSync

            if settings.cloud_legacy_certificate is None or settings.cloud_legacy_password is None:
                raise ConfigurationError("QQ 控制端缺少凭据")
            cloud_client = CloudClient(
                settings.cloud_legacy_port, settings.cloud_legacy_certificate,
                settings.cloud_legacy_password.get_secret_value(),
            )
            cloud_sync = CloudSync(db, cloud_client)

        napcat = NapCatClient(
            settings.napcat_api_base,
            settings.napcat_access_token.get_secret_value()
            if settings.napcat_access_token
            else None,
            snowluma=settings.cloud_mode,
        )
        notifier = AdminNotifier(db, napcat)
        collector = MessageCollector(db, napcat)
        backfill = MessageBackfill(db, napcat, collector, serve_summaries=not settings.cloud_mode)
        backfill_wake = asyncio.Event() if settings.cloud_mode else None
        ws_token = settings.napcat_ws_access_token or settings.napcat_access_token
        connection = ConnectionManager(
            settings.napcat_ws_url,
            napcat,
            collector.handle_event,
            access_token=ws_token.get_secret_value() if ws_token else None,
            on_connected=backfill_wake.set if backfill_wake is not None else None,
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
        oauth = CloudOAuth(db, settings, graph) if settings.cloud_mode else OAuthManager(db, settings, graph)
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
            serve_summaries=not settings.cloud_mode,
        )
        services = Services(
            settings=settings,
            db=db,
            napcat=napcat,
            notifier=notifier,
            collector=collector,
            connection=connection,
            backfill=backfill,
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
            cloud_client=cloud_client,
            cloud_sync=cloud_sync,
        )
        app.state.services = services
        after_summary = _build_after_summary(services)
        summaries.set_after_summary(after_summary)

        if cloud_sync is not None:
            cloud_sync.set_after_summary(after_summary)
            try:
                await cloud_sync.sync()
            except CloudError as error:
                logger.warning("首轮群列表与摘要同步失败：%s", error)
            background.append(asyncio.create_task(_sync_cloud_summaries(cloud_sync), name="cloud-sync"))
        else:
            try:
                await browser.start()
            except Exception:
                logger.error("AI 浏览器启动失败，自动总结将等待手动恢复")

        if settings.enable_napcat:
            connection.start()
            background.append(
                asyncio.create_task(
                    _message_backfill_loop(db, backfill, wake=backfill_wake),
                    name="message-backfill",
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
            if isinstance(services.oauth, CloudOAuth):
                services.oauth.close()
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
        if cloud_client is not None:
            cloud_client.close()
        db.dispose()
        lock.release()
        logger.info("QQSummarizer 已停止")


def get_default_settings() -> Settings:
    return get_settings()
