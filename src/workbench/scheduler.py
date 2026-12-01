"""Pure-Python APScheduler orchestration for hourly WeChat digests and media sync."""

from __future__ import annotations

import logging
from contextlib import ExitStack
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from workbench.config import Settings
from workbench.db import WorkbenchDB
from workbench.instance_lock import SCHEDULER_LOCK, WECHAT_WATCHER_LOCK, InstanceLock
from workbench.media_sync import sync_from_mediacrawler_sqlite
from workbench.rss_ingest import sync_all_rss_creators
from workbench.wechat_digest import run_hourly_digest
from workbench.wechat_watcher import WeChatWatcher

logger = logging.getLogger(__name__)


def _hourly_digest_job(db: WorkbenchDB, settings: Settings) -> None:
    try:
        result = run_hourly_digest(db, settings)
        if result.skipped:
            logger.info(
                "Hourly digest skipped (pending=%d, noise_filtered=%d).",
                result.total_pending,
                result.noise_count,
            )
            return
        logger.info(
            "Hourly digest #%s saved (%d kept, %d noise, %d alerts) -> %s",
            result.digest_id,
            result.kept_count,
            result.noise_count,
            len(result.high_priority),
            result.markdown_path,
        )
    except Exception:
        logger.exception("Hourly WeChat digest job failed.")


def _mediacrawler_sync_job(db: WorkbenchDB, settings: Settings) -> None:
    if settings.mediacrawler_db_file.exists():
        try:
            summary = sync_from_mediacrawler_sqlite(db, settings.mediacrawler_db_file)
            if summary["posts_synced"] > 0:
                logger.info("Periodic media sync completed: %s", summary)
        except Exception:
            logger.exception("Periodic MediaCrawler sync job failed.")

    try:
        rss_summary = sync_all_rss_creators(db)
        if rss_summary["posts_synced"] > 0:
            logger.info("Periodic RSS sync completed: %s", rss_summary)
    except Exception:
        logger.exception("Periodic RSS sync job failed.")


def build_scheduler(
    settings: Settings,
    *,
    db: WorkbenchDB | None = None,
    digest_minute: int = 0,
    sync_minutes: int = 15,
    background: bool = False,
) -> BaseScheduler:
    """Create and configure the APScheduler instance with hourly digest and sync jobs."""
    database = db or WorkbenchDB(settings.db_file)
    database.init_schema()

    scheduler_cls: type[BaseScheduler] = BackgroundScheduler if background else BlockingScheduler
    scheduler = scheduler_cls(timezone="Asia/Shanghai")

    scheduler.add_job(
        _hourly_digest_job,
        trigger=CronTrigger(minute=digest_minute, second=5),
        args=[database, settings],
        id="hourly_wechat_digest",
        name="Hourly WeChat AI Digest",
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )

    if sync_minutes > 0:
        scheduler.add_job(
            _mediacrawler_sync_job,
            trigger=IntervalTrigger(minutes=sync_minutes),
            args=[database, settings],
            id="mediacrawler_sync",
            name="MediaCrawler SQLite Sync",
            coalesce=True,
            max_instances=1,
        )

    return scheduler


def run_scheduler_service(
    settings: Settings,
    *,
    with_wechat: bool = False,
    chats: list[str] | None = None,
    digest_minute: int = 0,
    sync_minutes: int = 15,
    run_digest_now: bool = False,
) -> None:
    """Run the workbench scheduler (optionally paired with live WeChat watching).

    Both the scheduler and (if requested) the WeChat watcher take a cross-process single-instance
    lock first, so launching bat 2 twice - or bat 2 while the dashboard already runs them - fails
    fast with ``AlreadyRunningError`` ("已在运行 (PID x)") instead of double-processing messages.
    """
    owner = "scheduler --with-wechat" if with_wechat else "scheduler"
    with ExitStack() as stack:
        stack.enter_context(InstanceLock(SCHEDULER_LOCK, settings.lock_dir, owner=owner))
        if with_wechat:
            stack.enter_context(InstanceLock(WECHAT_WATCHER_LOCK, settings.lock_dir, owner=owner))
        _run_scheduler_service_locked(
            settings,
            with_wechat=with_wechat,
            chats=chats,
            digest_minute=digest_minute,
            sync_minutes=sync_minutes,
            run_digest_now=run_digest_now,
        )


def _run_scheduler_service_locked(
    settings: Settings,
    *,
    with_wechat: bool,
    chats: list[str] | None,
    digest_minute: int,
    sync_minutes: int,
    run_digest_now: bool,
) -> None:
    db = WorkbenchDB(settings.db_file)
    db.init_schema()

    if run_digest_now:
        _hourly_digest_job(db, settings)

    if with_wechat:
        listen_chats = chats if chats is not None else settings.listen_chat_list
        scheduler = build_scheduler(
            settings,
            db=db,
            digest_minute=digest_minute,
            sync_minutes=sync_minutes,
            background=True,
        )
        scheduler.start()
        logger.info(
            "Background scheduler started (digest at minute %02d, media sync every %dm).",
            digest_minute,
            sync_minutes,
        )
        watcher = WeChatWatcher(
            db,
            listen_chats,
            download_dir=settings.db_file.parent / "wechat_files",
            poll_seconds=settings.wechat_poll_seconds,
            on_message=lambda msg: print(
                f"[{msg['received_at']}] [{msg['chat_name']}] {msg['sender']}: {msg['content']}"
            ),
        )
        try:
            watcher.run_forever()
        finally:
            scheduler.shutdown(wait=False)
        return

    scheduler = build_scheduler(
        settings,
        db=db,
        digest_minute=digest_minute,
        sync_minutes=sync_minutes,
        background=False,
    )
    logger.info(
        "Blocking scheduler started (digest at minute %02d, media sync every %dm). Press Ctrl+C to stop.",
        digest_minute,
        sync_minutes,
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown(wait=False)


def describe_scheduler_jobs(scheduler: BaseScheduler) -> list[dict[str, Any]]:
    """Return metadata for scheduled jobs (useful for status inspection and testing)."""
    return [
        {
            "id": job.id,
            "name": job.name,
            "trigger": str(job.trigger),
        }
        for job in scheduler.get_jobs()
    ]
