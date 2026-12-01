"""Thread-safe runtime controller for WeChat watcher, APScheduler, and MediaCrawler jobs."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from urllib.parse import urlsplit
from collections import deque
from typing import Any, Callable

from openai import OpenAI

from workbench.config import Settings, update_env_file
from workbench.creator_analyzer import analyze_post, build_creator_profile
from workbench.db import WorkbenchDB, now_iso
from workbench.instance_lock import (
    SCHEDULER_LOCK,
    WECHAT_WATCHER_LOCK,
    InstanceLock,
    lock_status,
)
from workbench.jobs import JobConflictError, JobContext, JobManager, ManagedJob
from workbench.media_sync import (
    PLATFORM_SPECS,
    mediacrawler_launch_prefix,
    mediacrawler_python_executable,
    sync_from_mediacrawler_sqlite,
)
from workbench.scheduler import build_scheduler, describe_scheduler_jobs
from workbench.video_asr import transcribe_pending_posts, transcribe_post
from workbench.wechat_digest import run_hourly_digest
from workbench.wechat_watcher import (
    WeChatWatcher,
    diagnose_wechat,
    list_wechat_sessions,
    pull_chat_messages,
)

logger = logging.getLogger(__name__)


__all__ = ["WorkbenchRuntime", "ManagedJob", "JobConflictError", "mask_secret"]


def mask_secret(secret: str) -> str:
    """Return a non-reversible masked preview of an API key."""
    cleaned = (secret or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "*" * len(cleaned)
    return f"{cleaned[:4]}...{cleaned[-4:]}"


class WorkbenchRuntime:
    """Coordinates live WeChat listening, APScheduler, and background MediaCrawler/ASR jobs."""

    def __init__(self, settings: Settings, db: WorkbenchDB) -> None:
        self.settings = settings
        self.db = db
        self._lock = threading.RLock()
        self._uia_lock = threading.RLock()

        # Live WeChat watcher state
        self._watcher: WeChatWatcher | None = None
        self._watcher_thread: threading.Thread | None = None
        self._watcher_started_at: str = ""
        self._watcher_error: str = ""
        self._watcher_msg_count: int = 0
        self._watcher_logs: deque[str] = deque(maxlen=150)

        # Background APScheduler state
        self._scheduler: Any = None

        # Background jobs: persisted in workbench.db, per-kind concurrency, cooperative cancel
        self.jobs = JobManager(db, history_limit=int(getattr(settings, "job_history_limit", 200)))

        # Cross-process single-instance locks (shared with `scheduler --with-wechat` / bat 2)
        self._watcher_lock: InstanceLock | None = None
        self._scheduler_lock: InstanceLock | None = None

    @property
    def _jobs(self) -> dict[str, ManagedJob]:  # backwards-compatible view used by older tests/tools
        return self.jobs._jobs

    def _new_lock(self, name: str) -> InstanceLock:
        return InstanceLock(name, self.settings.lock_dir, owner="dashboard 看板")

    @property
    def env_file(self) -> Any:
        return self.settings.project_root / ".env"

    def update_wechat_settings(self, *, listen_chats: str, my_names: str) -> dict[str, Any]:
        """Update WeChat monitoring settings in memory and persist to `.env`."""
        cleaned_chats = ",".join(c.strip() for c in listen_chats.split(",") if c.strip())
        cleaned_names = ",".join(n.strip() for n in my_names.split(",") if n.strip())
        with self._lock:
            self.settings.wechat_listen_chats = cleaned_chats
            self.settings.wechat_my_names = cleaned_names
            update_env_file(
                self.env_file,
                {
                    "WECHAT_LISTEN_CHATS": cleaned_chats,
                    "WECHAT_MY_NAMES": cleaned_names,
                },
            )
            return {
                "listen_chats": self.settings.listen_chat_list,
                "my_names": self.settings.my_name_list,
            }

    def get_llm_settings(self) -> dict[str, Any]:
        """Return current OpenAI-compatible LLM settings with the API key masked."""
        with self._lock:
            key = self.settings.llm_api_key
            return {
                "base_url": self.settings.llm_base_url,
                "model": self.settings.llm_model,
                "api_key_configured": bool(key.strip()),
                "api_key_masked": mask_secret(key),
            }

    def update_llm_settings(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        clear_key: bool = False,
    ) -> dict[str, Any]:
        """Update OpenAI-compatible LLM settings in memory and persist to `.env`."""
        clean_url = base_url.strip().rstrip("/")
        clean_model = model.strip()
        if not clean_url or not (clean_url.startswith("http://") or clean_url.startswith("https://")):
            raise ValueError("Base URL 必须以 http:// 或 https:// 开头。")
        if not clean_model:
            raise ValueError("模型名称（LLM_MODEL）不能为空。")

        with self._lock:
            self.settings.llm_base_url = clean_url
            self.settings.llm_model = clean_model
            updates: dict[str, str] = {
                "LLM_BASE_URL": clean_url,
                "LLM_MODEL": clean_model,
            }
            if clear_key:
                self.settings.llm_api_key = ""
                updates["LLM_API_KEY"] = ""
            elif api_key is not None and api_key.strip():
                clean_key = api_key.strip()
                self.settings.llm_api_key = clean_key
                updates["LLM_API_KEY"] = clean_key

            update_env_file(self.env_file, updates)
            return self.get_llm_settings()

    def test_llm_connection(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        client: OpenAI | None = None,
    ) -> dict[str, Any]:
        """Send a minimal completion probe to verify LLM endpoint reachability and credentials."""
        with self._lock:
            saved_url = self.settings.llm_base_url.strip().rstrip("/")
            target_url = (base_url or saved_url).strip().rstrip("/")
            target_model = (model or self.settings.llm_model).strip()
            explicit_key = (api_key or "").strip()
            same_endpoint = target_url.lower() == saved_url.lower()
            # Security: the saved key is only ever sent to the saved endpoint. Probing a different
            # Base URL requires the caller to supply the key explicitly (prevents key exfiltration).
            target_key = explicit_key or (self.settings.llm_api_key.strip() if same_endpoint else "")

        if not target_url or not (target_url.startswith("http://") or target_url.startswith("https://")):
            raise ValueError("Base URL 必须以 http:// 或 https:// 开头。")
        if not target_model:
            raise ValueError("模型名称不能为空。")

        host = (urlsplit(target_url).hostname or "").lower()
        is_local = host in ("127.0.0.1", "localhost", "::1")
        if not target_key and not is_local:
            if not same_endpoint:
                raise ValueError("Base URL 与已保存的不同：出于安全考虑不会使用已保存的 API Key，请在输入框中填写要测试的 API Key。")
            if client is None:
                raise ValueError("请先填写或保存 API Key。")

        probe_client = client or OpenAI(
            api_key=target_key or "ollama",
            base_url=target_url,
            timeout=20.0,
        )
        t0 = time.perf_counter()
        resp = probe_client.chat.completions.create(
            model=target_model,
            messages=[{"role": "user", "content": "Reply with OK"}],
            max_tokens=12,
            temperature=0.0,
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        reply = str((resp.choices[0].message.content or "") if resp.choices else "").strip()
        return {
            "ok": True,
            "base_url": target_url,
            "model": target_model,
            "latency_ms": elapsed_ms,
            "reply": reply,
        }

    def check_wechat(self) -> dict[str, Any]:
        """Run WeChat diagnostics safely under the UIA lock."""
        with self._uia_lock:
            diag = diagnose_wechat(self.settings.db_file.parent / "wechat_files")
        return {
            "process_running": diag.process_running,
            "detected_versions": diag.detected_versions,
            "desktop_name": diag.desktop_name,
            "visible_windows": diag.visible_windows,
            "wxauto_connected": diag.wxauto_connected,
            "nickname": diag.nickname,
            "session_count": diag.session_count,
            "error": diag.error,
        }

    def list_wechat_sessions(self) -> list[dict[str, str]]:
        """List active WeChat sidebar sessions."""
        with self._uia_lock:
            return list_wechat_sessions(self.settings.db_file.parent / "wechat_files")

    def pull_wechat_history(
        self,
        *,
        chats: list[str] | None = None,
        load_times: int = 0,
        exact: bool = False,
    ) -> dict[str, Any]:
        """Pull current and earlier cached messages from WeChat windows into SQLite."""
        target_chats = chats if chats else self.settings.listen_chat_list
        with self._uia_lock:
            return pull_chat_messages(
                self.db,
                target_chats,
                download_dir=self.settings.db_file.parent / "wechat_files",
                load_times=max(0, min(int(load_times), 30)),
                exact=exact,
            )

    def start_wechat_watcher(self, chats: list[str] | None = None) -> dict[str, Any]:
        """Start WeChatWatcher in a background thread."""
        with self._lock:
            if self._watcher_thread and self._watcher_thread.is_alive():
                return self.wechat_status()

            target_chats = [c.strip() for c in (chats or self.settings.listen_chat_list) if c.strip()]
            if not target_chats:
                raise ValueError("请先在前端或 .env 中填写要监听的微信群聊/联系人名称。")

            # Refuse to attach a second listener when bat 2 / another dashboard already runs one.
            lock = self._new_lock(WECHAT_WATCHER_LOCK).acquire()  # raises AlreadyRunningError
            self._watcher_lock = lock

            self._watcher_error = ""
            self._watcher_msg_count = 0
            self._watcher_started_at = now_iso()
            self._watcher_logs.clear()

            def _on_msg(msg: dict[str, Any]) -> None:
                self._watcher_msg_count += 1
                line = f"[{msg['received_at'][11:19]}] [{msg['chat_name']}] {msg['sender']}: {msg['content']}"
                self._watcher_logs.append(line)

            watcher = WeChatWatcher(
                self.db,
                target_chats,
                download_dir=self.settings.db_file.parent / "wechat_files",
                poll_seconds=self.settings.wechat_poll_seconds,
                on_message=_on_msg,
            )

            ready_event = threading.Event()
            startup_error: list[str] = []

            def _worker() -> None:
                try:
                    with self._uia_lock:
                        watcher.start_listening()
                    self._watcher_logs.append(f"[{now_iso()[11:19]}] 已挂载监听: {', '.join(target_chats)}")
                    ready_event.set()
                    watcher.wait_until_stopped()
                except Exception as exc:
                    self._watcher_error = str(exc)
                    self._watcher_logs.append(f"[{now_iso()[11:19]}] 监听异常: {exc}")
                    startup_error.append(str(exc))
                    ready_event.set()
                finally:
                    watcher.stop()
                    lock.release()

            self._watcher = watcher
            self._watcher_thread = threading.Thread(target=_worker, name="wechat-watcher", daemon=True)
            self._watcher_thread.start()
            ready_event.wait(timeout=8.0)

            if startup_error:
                raise RuntimeError(startup_error[0])
            return self.wechat_status()

    def stop_wechat_watcher(self) -> dict[str, Any]:
        """Stop background WeChatWatcher if running."""
        with self._lock:
            if self._watcher is not None:
                self._watcher.stop()
            if self._watcher_thread and self._watcher_thread.is_alive():
                self._watcher_thread.join(timeout=3.0)
            self._watcher = None
            self._watcher_thread = None
            if self._watcher_lock is not None:
                self._watcher_lock.release()
                self._watcher_lock = None
            return self.wechat_status()

    def wechat_status(self) -> dict[str, Any]:
        running = bool(self._watcher_thread and self._watcher_thread.is_alive())
        return {
            "running": running,
            "chats": self._watcher.chats if self._watcher else self.settings.listen_chat_list,
            "started_at": self._watcher_started_at if running else "",
            "message_count": self._watcher_msg_count,
            "error": self._watcher_error,
            "recent_logs": list(self._watcher_logs),
            "external": self._external_owner(WECHAT_WATCHER_LOCK) if not running else None,
        }

    def _external_owner(self, name: str) -> dict[str, Any] | None:
        """Describe another process holding a lock (e.g. bat 2), so the UI can explain why start fails."""
        try:
            info = lock_status(name, self.settings.lock_dir)
        except Exception:
            return None
        if info.get("locked") and not info.get("this_process"):
            return {"pid": info.get("pid"), "owner": info.get("owner", ""), "started_at": info.get("started_at", "")}
        return None

    def start_scheduler(self, *, digest_minute: int = 0, sync_minutes: int = 15) -> dict[str, Any]:
        """Start background APScheduler service."""
        with self._lock:
            if self._scheduler is not None and getattr(self._scheduler, "running", False):
                return self.scheduler_status()
            lock = self._new_lock(SCHEDULER_LOCK).acquire()  # raises AlreadyRunningError
            try:
                sched = build_scheduler(
                    self.settings,
                    db=self.db,
                    digest_minute=digest_minute,
                    sync_minutes=sync_minutes,
                    background=True,
                )
                sched.start()
            except Exception:
                lock.release()
                raise
            self._scheduler = sched
            self._scheduler_lock = lock
            return self.scheduler_status()

    def stop_scheduler(self) -> dict[str, Any]:
        """Shut down background APScheduler service."""
        with self._lock:
            if self._scheduler is not None:
                try:
                    self._scheduler.shutdown(wait=False)
                except Exception as exc:
                    logger.warning("Scheduler shutdown warning: %s", exc)
                self._scheduler = None
            if self._scheduler_lock is not None:
                self._scheduler_lock.release()
                self._scheduler_lock = None
            return self.scheduler_status()

    def scheduler_status(self) -> dict[str, Any]:
        running = bool(self._scheduler is not None and getattr(self._scheduler, "running", False))
        jobs = describe_scheduler_jobs(self._scheduler) if running else []
        return {
            "running": running,
            "jobs": jobs,
            "external": self._external_owner(SCHEDULER_LOCK) if not running else None,
        }

    def start_crawl_job(
        self,
        *,
        platform: str,
        crawler_type: str = "creator",
        target: str,
        login_type: str = "qrcode",
        cookies: str = "",
        max_notes: int = 15,
    ) -> dict[str, Any]:
        """Launch MediaCrawler asynchronously, stream logs, and sync output to workbench.db."""
        cleaned_target = target.strip()
        if not cleaned_target:
            raise ValueError("请输入博主主页 URL / ID、作品链接或搜索关键词。")
        if platform not in PLATFORM_SPECS:
            raise ValueError(f"不支持的平台: {platform}")
        if crawler_type not in ("creator", "detail", "search"):
            raise ValueError(f"不支持的采集模式: {crawler_type}")

        py_exe = mediacrawler_python_executable(self.settings.mediacrawler_root)
        cookie_value = cookies.strip() if login_type == "cookie" else ""
        launch_prefix, launch_env = mediacrawler_launch_prefix(py_exe, cookies=cookie_value)
        cmd = [
            *launch_prefix,
            "--platform",
            platform,
            "--lt",
            login_type,
            "--type",
            crawler_type,
            "--save_data_option",
            "sqlite",
            "--crawler_max_notes_count",
            str(max(1, min(int(max_notes), 200))),
        ]
        if crawler_type == "creator":
            cmd.extend(["--creator_id", cleaned_target])
        elif crawler_type == "detail":
            cmd.extend(["--specified_id", cleaned_target])
        else:
            cmd.extend(["--keywords", cleaned_target])

        # Cookies are passed via the WORKBENCH_MC_COOKIES env var (see media_sync.mediacrawler_launch_prefix),
        # never on the command line where Task Manager / process listings would expose them.

        job, created = self.jobs.register(
            "crawl",
            f"[{platform}/{crawler_type}] {cleaned_target[:60]}",
            params={"platform": platform, "crawler_type": crawler_type, "max_notes": max_notes},
        )
        if not created:  # pragma: no cover - crawl jobs are not deduplicated
            return job.to_dict()

        def _crawl(ctx: JobContext) -> dict[str, Any]:
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env.update(launch_env)
            ctx.progress(0, 0, "启动 MediaCrawler（首次可能需要扫码登录）")
            proc = subprocess.Popen(
                cmd,
                cwd=self.settings.mediacrawler_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            ctx.attach_process(proc)
            lines = 0
            if proc.stdout:
                for line in proc.stdout:
                    clean_line = line.rstrip()
                    if clean_line:
                        lines += 1
                        ctx.log(clean_line)
                        if lines % 10 == 0:
                            ctx.progress(0, 0, f"采集中… 已输出 {lines} 行日志")
            rc = proc.wait()
            job.return_code = rc
            ctx.attach_process(None)
            ctx.check_cancel()
            if rc != 0:
                raise RuntimeError(f"MediaCrawler 退出码: {rc}")
            ctx.progress(1, 2, "同步采集结果到 workbench.db")
            return sync_from_mediacrawler_sqlite(
                self.db,
                self.settings.mediacrawler_db_file,
                platforms=[platform],
            )

        self.jobs.run(job, _crawl, thread_name=f"crawl-{job.job_id}")
        return job.to_dict()

    def start_transcribe_batch_job(
        self,
        *,
        creator_id: int | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Run pending video transcription asynchronously; cancellable between videos."""
        label = f"博主 #{creator_id} 视频转写" if creator_id else "批量待转写视频"

        def _batch(ctx: JobContext) -> dict[str, Any]:
            ctx.log("开始提取视频字幕或调用本地 Whisper 转写...")
            res = transcribe_pending_posts(
                self.db,
                self.settings,
                creator_id=creator_id,
                limit=limit,
                on_progress=ctx.progress,
                should_cancel=ctx.should_cancel,
            )
            verb = "已取消" if res.get("canceled") else "完成"
            ctx.log(f"{verb}：检查 {res['checked']} 个视频，成功转写 {res['transcribed']} 个。")
            return res

        return self.jobs.submit(
            "transcribe",
            label,
            _batch,
            params={"creator_id": creator_id, "limit": limit},
        )

    # ------------------------------------------------------------------ async LLM / ASR jobs

    def start_transcribe_post_job(self, post_id: int, *, force: bool = False) -> dict[str, Any]:
        post = self.db.get_creator_post(post_id)
        if not post:
            raise ValueError(f"未找到作品 ID={post_id}")

        def _one(ctx: JobContext) -> dict[str, Any]:
            ctx.progress(0, 1, "提取字幕 / Whisper 转写中")
            res = transcribe_post(self.db, self.settings, post_id, force=force)
            ctx.log(f"转写完成：{res.get('chars', 0)} 字")
            return res

        return self.jobs.submit(
            "transcribe_post",
            f"视频转写 · {str(post.get('title') or post_id)[:40]}",
            _one,
            params={"post_id": post_id, "force": force},
            dedupe_key=f"transcribe_post:{post_id}",
        )

    def start_analyze_job(self, post_id: int, *, force: bool = False, llm: Any = None) -> dict[str, Any]:
        post = self.db.get_creator_post(post_id)
        if not post:
            raise ValueError(f"未找到作品 ID={post_id}")

        def _analyze(ctx: JobContext) -> dict[str, Any]:
            ctx.progress(0, 1, "AI 单篇拆解中")
            res = analyze_post(self.db, self.settings, post_id, llm=llm, force=force, should_cancel=ctx.should_cancel)
            ctx.log("命中缓存，未重复调用模型" if res.get("cached") else "拆解完成")
            return res

        return self.jobs.submit(
            "analyze",
            f"单篇拆解 · {str(post.get('title') or post_id)[:40]}",
            _analyze,
            params={"post_id": post_id, "force": force},
            dedupe_key=f"analyze:{post_id}",
        )

    def start_profile_job(
        self,
        creator_id: int,
        *,
        window_size: int = 30,
        analyze_missing: bool = True,
        llm: Any = None,
    ) -> dict[str, Any]:
        creator = self.db.get_creator(creator_id)
        if not creator:
            raise ValueError(f"未找到博主 ID={creator_id}")

        def _profile(ctx: JobContext) -> dict[str, Any]:
            res = build_creator_profile(
                self.db,
                self.settings,
                creator_id,
                window_size=window_size,
                llm=llm,
                analyze_missing=analyze_missing,
                on_progress=ctx.progress,
                should_cancel=ctx.should_cancel,
            )
            ctx.log(f"画像完成：样本 {res.get('window_post_count', 0)} 篇")
            return res

        return self.jobs.submit(
            "profile",
            f"博主画像 · {creator.get('name') or creator_id}",
            _profile,
            params={"creator_id": creator_id, "window_size": window_size},
            dedupe_key=f"profile:{creator_id}",
        )

    def start_digest_job(
        self,
        *,
        summarizer: Any = None,
        since_iso: str | None = None,
        until_iso: str | None = None,
        chat_names: list[str] | None = None,
        include_summarized: bool = False,
        notify: bool = False,
        serializer: Callable[[Any], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        def _digest(ctx: JobContext) -> dict[str, Any]:
            ctx.progress(0, 0, "读取待处理消息并去噪")
            res = run_hourly_digest(
                self.db,
                self.settings,
                summarizer=summarizer,
                since_iso=since_iso,
                until_iso=until_iso,
                chat_names=chat_names,
                include_summarized=include_summarized,
                dry_run=False,
                notify=notify,
                on_progress=ctx.progress,
                should_cancel=ctx.should_cancel,
            )
            if res.skipped:
                ctx.log(f"无需生成：待处理 {res.total_pending} 条，噪音 {res.noise_count} 条")
            else:
                ctx.log(f"简报 #{res.digest_id} 已保存：有效 {res.kept_count} 条，提醒 {len(res.high_priority)} 条")
            return serializer(res) if serializer else dict(res.__dict__)

        scope = "、".join(chat_names) if chat_names else "全部会话"
        return self.jobs.submit(
            "digest",
            f"微信 AI 简报 · {scope}"[:60],
            _digest,
            params={"since": since_iso or "", "until": until_iso or "", "chats": chat_names or []},
        )

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        """Request cancellation: kills a MediaCrawler subprocess, or stops cooperatively at the next checkpoint."""
        return self.jobs.cancel(job_id)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)

    def list_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        return self.jobs.list(limit=limit)

    def shutdown(self) -> None:
        """Stop watcher, scheduler, and running jobs gracefully."""
        self.stop_wechat_watcher()
        self.stop_scheduler()
        self.jobs.shutdown()
