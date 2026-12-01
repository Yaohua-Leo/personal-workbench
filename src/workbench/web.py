"""FastAPI backend and static frontend serving for the interactive local AI workbench."""

from __future__ import annotations

import ipaddress
import logging
import secrets
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from workbench.config import Settings, load_settings
from workbench.creator_analyzer import JsonCompleterProtocol, analyze_post, build_creator_profile
from workbench.db import WorkbenchDB
from workbench.media_sync import sync_from_mediacrawler_sqlite
from workbench.rss_ingest import register_rss_creator, sync_all_rss_creators
from workbench.instance_lock import AlreadyRunningError
from workbench.jobs import JobConflictError
from workbench.runtime import WorkbenchRuntime
from workbench.video_asr import transcribe_post
from workbench.wechat_digest import SummarizerProtocol, run_hourly_digest

STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)

# Per-launch CSRF token: injected into index.html (same-origin only) and required on every write request.
TOKEN_HEADER = "X-Workbench-Token"
TOKEN_PLACEHOLDER = "__WORKBENCH_TOKEN__"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
REMOTE_OPT_IN_ENV = "DASHBOARD_ALLOW_REMOTE"


def is_loopback_host(host: str) -> bool:
    """True for localhost / 127.0.0.0/8 / ::1."""
    cleaned = (host or "").strip().strip("[]").lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def check_bind_host(settings: Settings, host: str) -> None:
    """Refuse non-loopback binds unless DASHBOARD_ALLOW_REMOTE=true is set explicitly."""
    if is_loopback_host(host):
        return
    if not settings.dashboard_allow_remote:
        raise ValueError(
            f"拒绝在非本机地址 {host} 上启动看板：这会把微信消息和 .env 配置暴露给局域网。"
            f"如确需远程访问，请在 .env 中设置 {REMOTE_OPT_IN_ENV}=true，"
            "并在 DASHBOARD_ALLOWED_HOSTS 中列出允许的主机名 / IP（写操作仍强制校验令牌）。"
        )


def default_allowed_hosts(settings: Settings) -> list[str]:
    hosts = list(LOOPBACK_HOSTS)
    if settings.dashboard_allow_remote:
        hosts.extend(h for h in settings.dashboard_allowed_host_list if h not in hosts)
    return hosts


class WeChatSettingsRequest(BaseModel):
    listen_chats: str = ""
    my_names: str = ""


class LlmSettingsRequest(BaseModel):
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: str = ""
    clear_key: bool = False


class LlmTestRequest(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""


class WeChatPullRequest(BaseModel):
    chats: list[str] = Field(default_factory=list)
    load_times: int = Field(default=0, ge=0, le=30)
    exact: bool = False


class WeChatWatchRequest(BaseModel):
    chats: list[str] = Field(default_factory=list)


class SchedulerStartRequest(BaseModel):
    digest_minute: int = Field(default=0, ge=0, le=59)
    sync_minutes: int = Field(default=15, ge=0, le=1440)


class DigestRunRequest(BaseModel):
    # background=True -> run as a persisted background job and return the job record immediately
    background: bool = False
    dry_run: bool = False
    notify: bool = False
    since: str = ""
    until: str = ""
    chats: list[str] = Field(default_factory=list)
    include_summarized: bool = False


class CrawlRequest(BaseModel):
    platform: str = "dy"
    crawler_type: str = "creator"
    target: str = Field(min_length=1)
    login_type: str = "qrcode"
    cookies: str = ""
    max_notes: int = Field(default=15, ge=1, le=200)


class BatchTranscribeRequest(BaseModel):
    creator_id: int | None = None
    limit: int = Field(default=10, ge=1, le=50)


class RssCreatorRequest(BaseModel):
    name: str = Field(min_length=1)
    feed_url: str = Field(min_length=1)
    platform: str = ""
    fetch_mode: str = "rsshub"


class AnalyzePostRequest(BaseModel):
    # background=True -> run as a persisted background job and return the job record immediately
    background: bool = False
    force: bool = False


class CreatorProfileRequest(BaseModel):
    # background=True -> run as a persisted background job and return the job record immediately
    background: bool = False
    window_size: int = Field(default=30, ge=1, le=100)
    analyze_missing: bool = True


class TranscribeRequest(BaseModel):
    # background=True -> run as a persisted background job and return the job record immediately
    background: bool = False
    force: bool = False


def create_app(
    settings: Settings | None = None,
    *,
    summarizer: SummarizerProtocol | None = None,
    analyzer_llm: JsonCompleterProtocol | None = None,
    runtime: WorkbenchRuntime | None = None,
    api_token: str | None = None,
    allowed_hosts: list[str] | None = None,
) -> FastAPI:
    """Create the FastAPI dashboard application with full runtime controls.

    Security model (local single-user app):
    - Host header must be loopback (or an explicitly allowed host) -> blocks DNS rebinding.
    - Every non-GET request must carry the per-launch token and, if the browser sends Origin,
      a same-host Origin -> blocks CSRF from other websites.
    """
    cfg = settings or load_settings()
    token = api_token or secrets.token_urlsafe(32)
    hosts = [h.lower() for h in (allowed_hosts or default_allowed_hosts(cfg))]
    db = WorkbenchDB(cfg.db_file)
    db.init_schema()
    rt = runtime or WorkbenchRuntime(cfg, db)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            rt.shutdown()

    app = FastAPI(title="本地 AI 工作台", version="0.3.0", lifespan=lifespan)
    app.state.runtime = rt
    app.state.api_token = token
    app.state.allowed_hosts = hosts

    @app.middleware("http")
    async def write_guard(request: Request, call_next):
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None:
                origin_host = (urlsplit(origin).hostname or "").lower() if origin != "null" else ""
                if origin_host not in hosts:
                    return JSONResponse({"detail": "已拒绝跨站请求（Origin 不受信任）。"}, status_code=403)
            if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
                return JSONResponse({"detail": "已拒绝跨站请求。"}, status_code=403)
            supplied = request.headers.get(TOKEN_HEADER, "")
            if not supplied or not secrets.compare_digest(supplied, token):
                return JSONResponse(
                    {"detail": "缺少或无效的工作台令牌，请刷新页面后重试（看板重启后令牌会更新）。"},
                    status_code=403,
                )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    # Added last => outermost: reject foreign Host headers before anything else runs.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> HTMLResponse:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html.replace(TOKEN_PLACEHOLDER, token),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        llm_cfg = rt.get_llm_settings()
        return {
            "db_file": str(cfg.db_file),
            "llm_base_url": llm_cfg["base_url"],
            "llm_model": llm_cfg["model"],
            "llm_key_configured": llm_cfg["api_key_configured"],
            "llm_api_key_masked": llm_cfg["api_key_masked"],
            "listen_chats": cfg.listen_chat_list,
            "my_names": cfg.my_name_list,
            "mediacrawler_db_exists": cfg.mediacrawler_db_file.exists(),
            "stats": db.get_stats(),
            "wechat_watcher": rt.wechat_status(),
            "scheduler": rt.scheduler_status(),
        }

    @app.get("/api/settings/llm")
    def api_get_llm_settings() -> dict[str, Any]:
        return rt.get_llm_settings()

    @app.put("/api/settings/llm")
    def api_update_llm_settings(req: LlmSettingsRequest) -> dict[str, Any]:
        try:
            return rt.update_llm_settings(
                base_url=req.base_url,
                model=req.model,
                api_key=req.api_key,
                clear_key=req.clear_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/settings/llm/test")
    def api_test_llm_connection(req: LlmTestRequest | None = None) -> dict[str, Any]:
        body = req or LlmTestRequest()
        try:
            return rt.test_llm_connection(
                base_url=body.base_url or None,
                model=body.model or None,
                api_key=body.api_key or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"模型接口连通性测试失败: {exc}") from exc

    @app.put("/api/settings/wechat")
    def api_update_wechat_settings(req: WeChatSettingsRequest) -> dict[str, Any]:
        return rt.update_wechat_settings(listen_chats=req.listen_chats, my_names=req.my_names)

    @app.post("/api/wechat/check")
    def api_wechat_check() -> dict[str, Any]:
        return rt.check_wechat()

    @app.get("/api/wechat/sessions")
    def api_wechat_sessions() -> dict[str, Any]:
        try:
            return {"sessions": rt.list_wechat_sessions()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"获取微信会话失败: {exc}") from exc

    @app.post("/api/wechat/pull")
    def api_wechat_pull(req: WeChatPullRequest) -> dict[str, Any]:
        try:
            chats = [c.strip() for c in req.chats if c.strip()] or None
            return rt.pull_wechat_history(chats=chats, load_times=req.load_times, exact=req.exact)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"拉取微信消息失败: {exc}") from exc

    @app.post("/api/wechat/watch/start")
    def api_wechat_watch_start(req: WeChatWatchRequest | None = None) -> dict[str, Any]:
        try:
            chats = [c.strip() for c in req.chats if c.strip()] if req and req.chats else None
            return rt.start_wechat_watcher(chats=chats)
        except AlreadyRunningError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"启动微信监听失败: {exc}") from exc

    @app.post("/api/wechat/watch/stop")
    def api_wechat_watch_stop() -> dict[str, Any]:
        return rt.stop_wechat_watcher()

    @app.get("/api/wechat/messages")
    def api_wechat_messages(
        chat_name: str = Query(default=""),
        since: str = Query(default=""),
        until: str = Query(default=""),
        include_summarized: bool = Query(default=True),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        chats = [chat_name.strip()] if chat_name.strip() else None
        rows = db.get_pending_wechat_messages(
            since_iso=since or None,
            until_iso=until or None,
            chat_names=chats,
            include_summarized=include_summarized,
            limit=limit,
        )
        # Return newest first for browsing
        rows.reverse()
        return {
            "messages": rows,
            "chat_names": db.list_wechat_chat_names(),
        }

    @app.post("/api/scheduler/start")
    def api_scheduler_start(req: SchedulerStartRequest | None = None) -> dict[str, Any]:
        body = req or SchedulerStartRequest()
        try:
            return rt.start_scheduler(digest_minute=body.digest_minute, sync_minutes=body.sync_minutes)
        except AlreadyRunningError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/scheduler/stop")
    def api_scheduler_stop() -> dict[str, Any]:
        return rt.stop_scheduler()

    @app.get("/api/digests")
    def api_digests(limit: int = Query(default=24, ge=1, le=100)) -> dict[str, Any]:
        return {
            "digests": db.list_recent_digests(limit=limit),
            "pending_messages": db.get_pending_wechat_messages(limit=50),
        }

    def _digest_payload(res: Any) -> dict[str, Any]:
        return {
            "digest_id": res.digest_id,
            "hour_start": res.hour_start,
            "hour_end": res.hour_end,
            "total_pending": res.total_pending,
            "kept_count": res.kept_count,
            "noise_count": res.noise_count,
            "high_priority": res.high_priority,
            "summaries": res.summaries,
            "markdown_path": res.markdown_path,
            "dry_run": res.dry_run,
            "skipped": res.skipped,
            "grouped_text": res.grouped_text,
        }

    def _conflict(exc: Exception) -> HTTPException:
        return HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/digests/run")
    def api_run_digest(req: DigestRunRequest) -> dict[str, Any]:
        chats = [c.strip() for c in req.chats if c.strip()] or None
        if req.background and not req.dry_run:
            try:
                return rt.start_digest_job(
                    summarizer=summarizer,
                    since_iso=req.since or None,
                    until_iso=req.until or None,
                    chat_names=chats,
                    include_summarized=req.include_summarized,
                    notify=req.notify,
                    serializer=_digest_payload,
                )
            except JobConflictError as exc:
                raise _conflict(exc) from exc
        try:
            res = run_hourly_digest(
                db,
                cfg,
                summarizer=summarizer,
                since_iso=req.since or None,
                until_iso=req.until or None,
                chat_names=chats,
                include_summarized=req.include_summarized,
                dry_run=req.dry_run,
                notify=req.notify,
            )
            return _digest_payload(res)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"生成微信简报失败: {exc}") from exc

    @app.post("/api/crawl")
    def api_start_crawl(req: CrawlRequest) -> dict[str, Any]:
        try:
            return rt.start_crawl_job(
                platform=req.platform,
                crawler_type=req.crawler_type,
                target=req.target,
                login_type=req.login_type,
                cookies=req.cookies,
                max_notes=req.max_notes,
            )
        except JobConflictError as exc:
            raise _conflict(exc) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/transcribe/batch")
    def api_transcribe_batch(req: BatchTranscribeRequest | None = None) -> dict[str, Any]:
        body = req or BatchTranscribeRequest()
        try:
            return rt.start_transcribe_batch_job(creator_id=body.creator_id, limit=body.limit)
        except JobConflictError as exc:
            raise _conflict(exc) from exc

    @app.get("/api/jobs")
    def api_list_jobs(limit: int = Query(default=15, ge=1, le=50)) -> dict[str, Any]:
        return {
            "jobs": rt.list_jobs(limit=limit),
            "wechat_watcher": rt.wechat_status(),
            "scheduler": rt.scheduler_status(),
        }

    @app.get("/api/jobs/{job_id}")
    def api_get_job(job_id: str) -> dict[str, Any]:
        job = rt.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"未找到任务: {job_id}")
        return job

    @app.post("/api/jobs/{job_id}/cancel")
    def api_cancel_job(job_id: str) -> dict[str, Any]:
        try:
            return rt.cancel_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/creators")
    def api_creators() -> dict[str, Any]:
        return {"creators": db.list_creators()}

    @app.post("/api/creators/rss")
    def api_add_rss_creator(req: RssCreatorRequest) -> dict[str, Any]:
        try:
            creator_id = register_rss_creator(
                db,
                name=req.name,
                feed_url=req.feed_url,
                platform=req.platform,
                fetch_mode=req.fetch_mode,
            )
            return {"creator_id": creator_id, "creator": db.get_creator(creator_id)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/rss/sync")
    def api_sync_rss() -> dict[str, Any]:
        return sync_all_rss_creators(db)

    @app.post("/api/media/sync")
    def api_sync_media() -> dict[str, Any]:
        if not cfg.mediacrawler_db_file.exists():
            raise HTTPException(
                status_code=404,
                detail=f"未找到 MediaCrawler SQLite 数据库: {cfg.mediacrawler_db_file}",
            )
        return sync_from_mediacrawler_sqlite(db, cfg.mediacrawler_db_file)

    @app.get("/api/posts")
    def api_posts(
        creator_id: int | None = Query(default=None),
        platform: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        posts = db.list_creator_posts(creator_id=creator_id, platform=platform, limit=limit)
        profiles = db.list_creator_profiles(creator_id=creator_id, limit=5)
        return {"posts": posts, "profiles": profiles}

    @app.post("/api/posts/{post_id}/transcribe")
    def api_transcribe_post(post_id: int, req: TranscribeRequest | None = None) -> dict[str, Any]:
        force = req.force if req else False
        if req is not None and req.background:
            try:
                return rt.start_transcribe_post_job(post_id, force=force)
            except JobConflictError as exc:
                raise _conflict(exc) from exc
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            return transcribe_post(db, cfg, post_id, force=force)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"视频转写失败: {exc}") from exc

    @app.post("/api/posts/{post_id}/analyze")
    def api_analyze_post(post_id: int, req: AnalyzePostRequest | None = None) -> dict[str, Any]:
        force = req.force if req else False
        if req is not None and req.background:
            try:
                return rt.start_analyze_job(post_id, force=force, llm=analyzer_llm)
            except JobConflictError as exc:
                raise _conflict(exc) from exc
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            return analyze_post(db, cfg, post_id, llm=analyzer_llm, force=force)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"单篇拆解失败: {exc}") from exc

    @app.post("/api/creators/{creator_id}/profile")
    def api_creator_profile(creator_id: int, req: CreatorProfileRequest | None = None) -> dict[str, Any]:
        body = req or CreatorProfileRequest()
        if body.background:
            try:
                return rt.start_profile_job(
                    creator_id,
                    window_size=body.window_size,
                    analyze_missing=body.analyze_missing,
                    llm=analyzer_llm,
                )
            except JobConflictError as exc:
                raise _conflict(exc) from exc
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            return build_creator_profile(
                db,
                cfg,
                creator_id,
                window_size=body.window_size,
                llm=analyzer_llm,
                analyze_missing=body.analyze_missing,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"博主画像生成失败: {exc}") from exc

    @app.get("/api/search")
    def api_search(
        q: str = Query(default=""),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        query = q.strip()
        if not query:
            return {"wechat_messages": [], "creator_posts": []}
        return {
            "wechat_messages": db.search_wechat_messages(query, limit=limit),
            "creator_posts": db.search_creator_posts(query, limit=limit),
        }

    return app


def run_dashboard(
    settings: Settings,
    *,
    host: str | None = None,
    port: int | None = None,
    open_browser: bool = True,
) -> None:
    """Start uvicorn server for the local web dashboard."""
    bind_host = host or settings.dashboard_host
    bind_port = port or settings.dashboard_port
    try:
        check_bind_host(settings, bind_host)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not is_loopback_host(bind_host):
        logger.warning("看板将监听非本机地址 %s（已显式开启 %s），写操作需令牌。", bind_host, REMOTE_OPT_IN_ENV)
        if bind_host in ("0.0.0.0", "::") and not settings.dashboard_allowed_host_list:
            logger.warning("未设置 DASHBOARD_ALLOWED_HOSTS：局域网访问会因 Host 校验被拒绝，仅本机可用。")
    app = create_app(settings)

    if open_browser:
        browse_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host
        url = f"http://{browse_host}:{bind_port}"
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    # log_config=None: keep the workbench's rotating-file + redaction logging instead of uvicorn's own.
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info", log_config=None)
