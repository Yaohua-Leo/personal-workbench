"""Command-line interface for the local AI workbench."""

from __future__ import annotations

import argparse
import json
import logging
from typing import Sequence

from workbench.config import Settings, load_settings
from workbench.creator_analyzer import analyze_post, build_creator_profile
from workbench.db import WorkbenchDB
from workbench.media_sync import PLATFORM_SPECS, run_mediacrawler, sync_from_mediacrawler_sqlite
from workbench.rss_ingest import register_rss_creator, sync_all_rss_creators
from workbench.scheduler import run_scheduler_service
from workbench.video_asr import transcribe_pending_posts, transcribe_post
from workbench.web import run_dashboard
from workbench.wechat_digest import run_hourly_digest
from workbench.wechat_watcher import WeChatWatcher, diagnose_wechat
from workbench.instance_lock import WECHAT_WATCHER_LOCK, AlreadyRunningError, InstanceLock
from workbench.logging_setup import configure_from_settings, configure_logging


def _configure_logging(verbose: bool, settings: Settings | None = None) -> None:
    """Console + rotating file log (output/logs/workbench.log) with secret redaction."""
    if settings is None:
        configure_logging(None, verbose=verbose)
        return
    configure_from_settings(settings, verbose=verbose)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workbench",
        description="本地 AI 工作台命令行工具（第一/二阶段：建库、微信监听、每小时 AI 简报、自媒体采集同步）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="初始化本地 workbench.db 数据库及输出目录")
    sub.add_parser("status", help="查看工作台配置与各数据表统计")
    sub.add_parser("wechat-check", help="诊断本机 PC 微信进程、窗口与 wxauto4 连接状态")
    sub.add_parser("menu", help="打开交互式中文启动菜单")

    watch_p = sub.add_parser("wechat-watch", help="启动微信消息实时监听并写入 workbench.db")
    watch_p.add_argument(
        "--chats",
        default="",
        help="逗号分隔的监听群聊/联系人名称（默认读取 .env 中的 WECHAT_LISTEN_CHATS）",
    )

    digest_p = sub.add_parser("digest", help="执行一次微信消息去噪与 AI 简报生成")
    digest_p.add_argument("--dry-run", action="store_true", help="只展示去噪与分组结果，不调用 LLM 且不改写数据库")
    digest_p.add_argument("--no-notify", action="store_true", help="禁用 Windows 本地弹窗提醒")
    digest_p.add_argument("--since", default="", help="起始时间 ISO-8601（可选）")
    digest_p.add_argument("--until", default="", help="结束时间 ISO-8601（可选）")

    digests_p = sub.add_parser("digests", help="查看最近生成的每小时微信简报记录")
    digests_p.add_argument("--limit", type=int, default=10, help="返回条数上限")

    sched_p = sub.add_parser("scheduler", help="启动纯 Python APScheduler 定时服务")
    sched_p.add_argument("--with-wechat", action="store_true", help="同时在前台启动微信实时监听")
    sched_p.add_argument("--chats", default="", help="覆盖 .env 中的监听群聊/联系人（逗号分隔）")
    sched_p.add_argument("--digest-minute", type=int, default=0, help="每小时第几分钟触发摘要（默认 0 分）")
    sched_p.add_argument("--sync-minutes", type=int, default=15, help="每隔几分钟同步一次 MediaCrawler（0 表示关闭）")
    sched_p.add_argument("--run-now", action="store_true", help="启动时立即执行一次微信简报")

    search_p = sub.add_parser("search", help="全文检索本地微信消息或博主作品")
    search_p.add_argument("query", help="搜索关键词")
    search_p.add_argument(
        "--scope",
        choices=("wechat", "posts", "all"),
        default="all",
        help="检索范围",
    )
    search_p.add_argument("--limit", type=int, default=20, help="返回条数上限")

    crawl_p = sub.add_parser("crawl", help="调用 MediaCrawler 采集指定平台内容并同步进 workbench.db")
    crawl_p.add_argument("--platform", required=True, choices=tuple(PLATFORM_SPECS.keys()))
    crawl_p.add_argument("--type", dest="crawler_type", default="creator", choices=("creator", "search", "detail"))
    crawl_p.add_argument("--lt", dest="login_type", default="qrcode", choices=("qrcode", "phone", "cookie"))
    crawl_p.add_argument("--creator-id", default="", help="指定博主 ID 或主页 URL（creator 模式）")
    crawl_p.add_argument("--specified-id", default="", help="指定作品 ID 或 URL（detail 模式）")
    crawl_p.add_argument("--keywords", default="", help="搜索关键词（search 模式）")
    crawl_p.add_argument("--max-notes", type=int, default=15, help="本次最多采集作品数")

    sync_p = sub.add_parser("sync-media", help="将 MediaCrawler SQLite 数据库同步进 workbench.db")
    sync_p.add_argument("--platform", default="", help="仅同步指定平台（留空则全量同步）")

    add_rss_p = sub.add_parser("add-rss", help="添加 RSSHub 或 WeWe-RSS 博主订阅")
    add_rss_p.add_argument("--name", required=True, help="博主/公众号名称")
    add_rss_p.add_argument("--url", required=True, help="RSS/Atom/JSON 订阅地址")
    add_rss_p.add_argument("--platform", default="", help="平台标识（留空则自动推断）")
    add_rss_p.add_argument("--mode", default="rsshub", choices=("rsshub", "wewe_rss"), help="抓取模式")

    sub.add_parser("sync-rss", help="同步所有已启用的 RSSHub / WeWe-RSS 订阅")

    tr_p = sub.add_parser("transcribe", help="提取视频字幕或本地 GPU Faster-Whisper 转写")
    tr_p.add_argument("--post-id", type=int, default=0, help="指定单个作品 ID")
    tr_p.add_argument("--creator-id", type=int, default=0, help="批量转写指定博主未转写视频")
    tr_p.add_argument("--limit", type=int, default=10, help="批量转写上限")
    tr_p.add_argument("--force", action="store_true", help="强制重新转写")

    ap_p = sub.add_parser("analyze-post", help="对单篇作品执行 Map 阶段 AI 拆解")
    ap_p.add_argument("--post-id", type=int, required=True, help="作品 ID")
    ap_p.add_argument("--force", action="store_true", help="强制重新分析")

    pr_p = sub.add_parser("profile-creator", help="对博主执行 Reduce 阶段纵向画像分析")
    pr_p.add_argument("--creator-id", type=int, required=True, help="博主 ID")
    pr_p.add_argument("--window", type=int, default=30, help="纳入最近作品数")

    dash_p = sub.add_parser("dashboard", help="启动本地双栏 Web 工作台看板")
    dash_p.add_argument("--host", default="", help="监听地址（默认 127.0.0.1）")
    dash_p.add_argument("--port", type=int, default=0, help="监听端口（默认 8765）")
    dash_p.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")

    return parser


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _run_menu(settings: Settings) -> int:
    """Interactive Chinese launcher menu for one-click Windows `.bat` startup."""
    default_dy_creator = "https://www.douyin.com/user/MS4wLjABAAAAB92s1iYJ6Kr4B6RpP3zenR2DywmkuBBX-RKYLExuNHk?from_tab_name=main"
    while True:
        print("\n================ 本地 AI 工作台 ================")
        print(f"监听对象: {', '.join(settings.listen_chat_list) or '(未配置)'}")
        print(f"LLM 接口: {settings.llm_base_url} ({settings.llm_model})")
        print("--------------------------------------------------")
        print("1. 微信连接自检 (wechat-check)")
        print("2. 仅启动微信实时监听 (wechat-watch)")
        print("3. 启动微信监听 + 每小时自动 AI 简报服务 (scheduler --with-wechat)")
        print("4. 立即执行一次微信去噪与 AI 简报 (digest)")
        print("5. 抓取指定抖音博主并同步入库 (crawl dy)")
        print("6. 同步 MediaCrawler 本地数据库 (sync-media)")
        print("7. 查看工作台统计与配置 (status)")
        print("8. 查看最近微信简报 (digests)")
        print("9. 启动本地双栏网页看板 (dashboard)")
        print("10. 同步 RSS 与批量转写待处理视频")
        print("0. 退出")
        choice = input("\n请输入序号: ").strip()

        if choice == "0":
            return 0
        if choice == "1":
            main(["wechat-check"])
        elif choice == "2":
            main(["wechat-watch"])
        elif choice == "3":
            main(["scheduler", "--with-wechat"])
        elif choice == "4":
            main(["digest"])
        elif choice == "5":
            url = input(f"请输入抖音博主主页 URL（回车使用默认示例）:\n> ").strip() or default_dy_creator
            main(["crawl", "--platform", "dy", "--type", "creator", "--creator-id", url])
        elif choice == "6":
            main(["sync-media"])
        elif choice == "7":
            main(["status"])
        elif choice == "8":
            main(["digests"])
        elif choice == "9":
            main(["dashboard"])
        elif choice == "10":
            main(["sync-rss"])
            main(["transcribe"])
        else:
            print("无效序号，请重新输入。")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    _configure_logging(args.verbose, settings)
    try:
        return _dispatch(args, settings)
    except AlreadyRunningError as exc:
        logging.getLogger("workbench.cli").warning("%s", exc)
        print(f"\n[已拦截] {exc}")
        return 3


def _dispatch(args: argparse.Namespace, settings: Settings) -> int:
    db = WorkbenchDB(settings.db_file)

    if args.command == "menu":
        return _run_menu(settings)

    if args.command == "init-db":
        db.init_schema()
        settings.digest_dir.mkdir(parents=True, exist_ok=True)
        settings.report_dir.mkdir(parents=True, exist_ok=True)
        print(f"已初始化数据库: {settings.db_file}")
        print(f"微信简报目录: {settings.digest_dir}")
        print(f"博主报告目录: {settings.report_dir}")
        return 0

    if args.command == "status":
        db.init_schema()
        _print_json(
            {
                "db_file": str(settings.db_file),
                "llm_base_url": settings.llm_base_url,
                "llm_model": settings.llm_model,
                "llm_key_configured": bool(settings.llm_api_key),
                "listen_chats": settings.listen_chat_list,
                "mediacrawler_db_exists": settings.mediacrawler_db_file.exists(),
                "stats": db.get_stats(),
            }
        )
        return 0

    if args.command == "wechat-check":
        diag = diagnose_wechat(settings.db_file.parent / "wechat_files")
        _print_json(
            {
                "process_running": diag.process_running,
                "detected_versions": diag.detected_versions,
                "desktop_name": diag.desktop_name,
                "visible_windows": diag.visible_windows,
                "wxauto_connected": diag.wxauto_connected,
                "nickname": diag.nickname,
                "session_count": diag.session_count,
                "error": diag.error,
            }
        )
        return 0 if diag.wxauto_connected else 1

    if args.command == "wechat-watch":
        chats = [c.strip() for c in args.chats.split(",") if c.strip()] if args.chats else settings.listen_chat_list
        watch_lock = InstanceLock(WECHAT_WATCHER_LOCK, settings.lock_dir, owner="wechat-watch")
        watch_lock.acquire()  # AlreadyRunningError -> friendly message in main()
        watcher = WeChatWatcher(
            db,
            chats,
            download_dir=settings.db_file.parent / "wechat_files",
            poll_seconds=settings.wechat_poll_seconds,
            on_message=lambda msg: print(f"[{msg['received_at']}] [{msg['chat_name']}] {msg['sender']}: {msg['content']}"),
        )
        try:
            watcher.run_forever()
        finally:
            watch_lock.release()
        return 0

    if args.command == "digest":
        result = run_hourly_digest(
            db,
            settings,
            since_iso=args.since or None,
            until_iso=args.until or None,
            dry_run=args.dry_run,
            notify=not args.no_notify,
        )
        _print_json(
            {
                "digest_id": result.digest_id,
                "hour_start": result.hour_start,
                "hour_end": result.hour_end,
                "total_pending": result.total_pending,
                "kept_count": result.kept_count,
                "noise_count": result.noise_count,
                "high_priority": result.high_priority,
                "summaries": result.summaries,
                "markdown_path": result.markdown_path,
                "notified": result.notified,
                "dry_run": result.dry_run,
                "skipped": result.skipped,
            }
        )
        if args.dry_run and result.grouped_text:
            print("\n--- Dry-run 分组消息预览 ---")
            print(result.grouped_text)
        return 0

    if args.command == "digests":
        db.init_schema()
        _print_json(db.list_recent_digests(limit=args.limit))
        return 0

    if args.command == "scheduler":
        chats = [c.strip() for c in args.chats.split(",") if c.strip()] if args.chats else None
        run_scheduler_service(
            settings,
            with_wechat=args.with_wechat,
            chats=chats,
            digest_minute=args.digest_minute,
            sync_minutes=args.sync_minutes,
            run_digest_now=args.run_now,
        )
        return 0

    if args.command == "search":
        db.init_schema()
        out: dict[str, object] = {}
        if args.scope in ("wechat", "all"):
            out["wechat_messages"] = db.search_wechat_messages(args.query, limit=args.limit)
        if args.scope in ("posts", "all"):
            out["creator_posts"] = db.search_creator_posts(args.query, limit=args.limit)
        _print_json(out)
        return 0

    if args.command == "crawl":
        rc = run_mediacrawler(
            settings.mediacrawler_root,
            platform=args.platform,
            crawler_type=args.crawler_type,
            login_type=args.login_type,
            creator_id=args.creator_id or None,
            specified_id=args.specified_id or None,
            keywords=args.keywords or None,
            max_notes=args.max_notes,
        )
        if rc != 0:
            print(f"MediaCrawler 退出码为 {rc}")
            return rc
        summary = sync_from_mediacrawler_sqlite(
            db,
            settings.mediacrawler_db_file,
            platforms=[args.platform],
        )
        _print_json(summary)
        return 0

    if args.command == "sync-media":
        platforms = [args.platform] if args.platform else None
        summary = sync_from_mediacrawler_sqlite(
            db,
            settings.mediacrawler_db_file,
            platforms=platforms,
        )
        _print_json(summary)
        return 0

    if args.command == "add-rss":
        creator_id = register_rss_creator(
            db,
            name=args.name,
            feed_url=args.url,
            platform=args.platform,
            fetch_mode=args.mode,
        )
        _print_json({"creator_id": creator_id, "creator": db.get_creator(creator_id)})
        return 0

    if args.command == "sync-rss":
        _print_json(sync_all_rss_creators(db))
        return 0

    if args.command == "transcribe":
        if args.post_id:
            _print_json(transcribe_post(db, settings, args.post_id, force=args.force))
        else:
            _print_json(
                transcribe_pending_posts(
                    db,
                    settings,
                    creator_id=args.creator_id or None,
                    limit=args.limit,
                )
            )
        return 0

    if args.command == "analyze-post":
        _print_json(analyze_post(db, settings, args.post_id, force=args.force))
        return 0

    if args.command == "profile-creator":
        _print_json(build_creator_profile(db, settings, args.creator_id, window_size=args.window))
        return 0

    if args.command == "dashboard":
        run_dashboard(
            settings,
            host=args.host or None,
            port=args.port or None,
            open_browser=not args.no_browser,
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
