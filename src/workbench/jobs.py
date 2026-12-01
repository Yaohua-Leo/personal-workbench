"""Background job manager: persisted state, progress, cooperative cancel and per-kind concurrency.

Jobs run in daemon threads. Their state lives in memory while running and is mirrored into the
``jobs`` table of workbench.db (throttled), so the 任务中心 keeps its history across restarts.
Jobs that were still active when the previous process died are flagged ``interrupted`` on start.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from workbench.db import WorkbenchDB, now_iso
from workbench.logging_setup import redact_secrets
from workbench.progress import OperationCanceled

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = frozenset({"queued", "running", "canceling"})
FINAL_STATUSES = frozenset({"succeeded", "failed", "canceled", "interrupted"})

# Concurrency groups: kind -> group, group -> max simultaneously active jobs.
KIND_GROUP = {
    "crawl": "crawl",
    "transcribe": "asr",  # batch transcribe
    "transcribe_post": "asr",  # single-video transcribe shares the GPU / Whisper model
    "digest": "digest",
    "analyze": "analyze",
    "profile": "profile",
}
GROUP_LIMITS = {"crawl": 1, "asr": 1, "digest": 1, "analyze": 3, "profile": 1}
GROUP_LABELS = {
    "crawl": "采集任务",
    "asr": "视频转写任务",
    "digest": "微信简报任务",
    "analyze": "单篇拆解任务",
    "profile": "博主画像任务",
}
PERSIST_INTERVAL_SECONDS = 1.0


class JobConflictError(RuntimeError):
    """Raised when a concurrency group is full."""

    def __init__(self, message: str, active: "ManagedJob") -> None:
        super().__init__(message)
        self.active = active


@dataclass
class ManagedJob:
    """State of an asynchronous background task."""

    job_id: str
    kind: str
    title: str
    status: str = "running"  # queued | running | canceling | succeeded | failed | canceled | interrupted
    started_at: str = field(default_factory=now_iso)
    finished_at: str = ""
    return_code: int | None = None
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=250))
    process: subprocess.Popen[str] | None = field(default=None, repr=False)
    progress_current: int = 0
    progress_total: int = 0
    progress_text: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_event.is_set()

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "return_code": self.return_code,
            "result": self.result,
            "error": self.error,
            "logs": list(self.logs),
            "progress": {
                "current": self.progress_current,
                "total": self.progress_total,
                "text": self.progress_text,
            },
            "params": self.params,
            "cancellable": self.status in ("queued", "running"),
        }


class JobContext:
    """Handle given to job functions for logging, progress and cancellation checks."""

    def __init__(self, manager: "JobManager", job: ManagedJob) -> None:
        self._manager = manager
        self.job = job

    @property
    def job_id(self) -> str:
        return self.job.job_id

    def log(self, line: str) -> None:
        self._manager.append_log(self.job, line)

    def progress(self, current: int, total: int, text: str = "") -> None:
        self._manager.set_progress(self.job, current, total, text)

    def should_cancel(self) -> bool:
        return self.job.cancel_requested

    def check_cancel(self) -> None:
        if self.job.cancel_requested:
            raise OperationCanceled()

    def attach_process(self, proc: subprocess.Popen[str] | None) -> None:
        self.job.process = proc
        if proc is not None and self.job.cancel_requested:
            self._manager._terminate(self.job)


JobFn = Callable[[JobContext], dict[str, Any] | None]


class JobManager:
    def __init__(self, db: WorkbenchDB | None, *, history_limit: int = 200) -> None:
        self.db = db
        self.history_limit = max(10, int(history_limit))
        self._lock = threading.RLock()
        self._jobs: dict[str, ManagedJob] = {}
        self._last_persist: dict[str, float] = {}
        self._threads: dict[str, threading.Thread] = {}
        self.interrupted_on_start = 0
        if self.db is not None:
            try:
                self.db.init_schema()
                self.interrupted_on_start = self.db.mark_interrupted_jobs()
                if self.interrupted_on_start:
                    logger.warning("上次退出时有 %d 个后台任务未完成，已标记为 interrupted。", self.interrupted_on_start)
                self.db.prune_jobs(self.history_limit)
            except Exception:
                logger.exception("初始化任务表失败，任务历史将仅保存在内存中。")
                self.db = None

    # ------------------------------------------------------------------ persistence
    def _persist(self, job: ManagedJob, *, force: bool = False) -> None:
        if self.db is None:
            return
        now = time.monotonic()
        if not force and now - self._last_persist.get(job.job_id, 0.0) < PERSIST_INTERVAL_SECONDS:
            return
        self._last_persist[job.job_id] = now
        try:
            self.db.save_job(job.to_dict())
        except Exception as exc:  # persistence must never break the job itself
            logger.warning("保存任务 %s 状态失败: %s", job.job_id, exc)

    def append_log(self, job: ManagedJob, line: str) -> None:
        clean = redact_secrets(str(line).rstrip())
        if clean:
            job.logs.append(clean)
            self._persist(job)

    def set_progress(self, job: ManagedJob, current: int, total: int, text: str = "") -> None:
        job.progress_current = max(0, int(current))
        job.progress_total = max(0, int(total))
        if text:
            job.progress_text = redact_secrets(text)[:200]
        self._persist(job)

    # ------------------------------------------------------------------ lifecycle
    def _active_in_group(self, group: str) -> list[ManagedJob]:
        return [j for j in self._jobs.values() if j.active and KIND_GROUP.get(j.kind, j.kind) == group]

    def register(
        self,
        kind: str,
        title: str,
        *,
        params: dict[str, Any] | None = None,
        dedupe_key: str = "",
    ) -> tuple[ManagedJob, bool]:
        """Create a job slot, enforcing concurrency. Returns (job, created)."""
        group = KIND_GROUP.get(kind, kind)
        with self._lock:
            if dedupe_key:
                for existing in self._jobs.values():
                    if existing.active and existing.dedupe_key == dedupe_key:
                        return existing, False
            active = self._active_in_group(group)
            limit = GROUP_LIMITS.get(group, 2)
            if len(active) >= limit:
                first = active[0]
                label = GROUP_LABELS.get(group, "同类任务")
                raise JobConflictError(
                    f"已有{label}在运行（#{first.job_id}：{first.title}），请等待完成或在任务中心终止后再试。",
                    first,
                )
            job = ManagedJob(
                job_id=uuid.uuid4().hex[:10],
                kind=kind,
                title=title,
                status="running",
                params=dict(params or {}),
                dedupe_key=dedupe_key,
            )
            self._jobs[job.job_id] = job
            self._trim_memory()
        self._persist(job, force=True)
        logger.info("后台任务 #%s 开始 [%s] %s", job.job_id, kind, title)
        return job, True

    def _trim_memory(self) -> None:
        finished = [j for j in self._jobs.values() if not j.active]
        overflow = len(self._jobs) - 100
        for job in finished[: max(0, overflow)]:
            self._jobs.pop(job.job_id, None)
            self._last_persist.pop(job.job_id, None)

    def finish(self, job: ManagedJob, status: str, *, result: dict[str, Any] | None = None, error: str = "") -> None:
        if result is not None:
            job.result = result
        if error:
            job.error = redact_secrets(error)
        job.status = status
        job.process = None
        job.finished_at = now_iso()
        if status == "succeeded" and job.progress_total:
            job.progress_current = job.progress_total
        self._persist(job, force=True)
        if self.db is not None:
            try:
                self.db.prune_jobs(self.history_limit)
            except Exception:
                pass
        logger.info("后台任务 #%s 结束: %s%s", job.job_id, status, f" ({job.error})" if job.error else "")

    def run(self, job: ManagedJob, fn: JobFn, *, thread_name: str = "") -> ManagedJob:
        """Execute ``fn`` in a daemon thread with standard success/failure/cancel handling."""
        ctx = JobContext(self, job)

        def _runner() -> None:
            try:
                result = fn(ctx)
                if job.cancel_requested or job.status == "canceling":
                    self.finish(job, "canceled", result=result or job.result, error=job.error or "已按请求终止")
                else:
                    self.finish(job, "succeeded", result=result or {})
            except OperationCanceled as exc:
                self.append_log(job, f"[系统] {exc}")
                self.finish(job, "canceled", error=str(exc))
            except Exception as exc:
                if job.cancel_requested:
                    self.finish(job, "canceled", error="已按请求终止")
                else:
                    logger.exception("后台任务 #%s 失败", job.job_id)
                    self.append_log(job, f"[ERROR] {exc}")
                    self.finish(job, "failed", error=str(exc))
            finally:
                with self._lock:
                    self._threads.pop(job.job_id, None)

        thread = threading.Thread(target=_runner, name=thread_name or f"job-{job.kind}-{job.job_id}", daemon=True)
        with self._lock:
            self._threads[job.job_id] = thread
        thread.start()
        return job

    def submit(
        self,
        kind: str,
        title: str,
        fn: JobFn,
        *,
        params: dict[str, Any] | None = None,
        dedupe_key: str = "",
    ) -> dict[str, Any]:
        job, created = self.register(kind, title, params=params, dedupe_key=dedupe_key)
        if not created:
            payload = job.to_dict()
            payload["deduplicated"] = True
            return payload
        self.run(job, fn)
        return job.to_dict()

    def _terminate(self, job: ManagedJob) -> None:
        proc = job.process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception as exc:
                logger.warning("终止任务 %s 子进程失败: %s", job.job_id, exc)

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            stored = self.db.get_job(job_id) if self.db is not None else None
            if stored is None:
                raise KeyError(f"未找到任务: {job_id}")
            return stored  # finished in an earlier session: nothing to cancel
        if not job.active:
            return job.to_dict()
        job.cancel_event.set()
        if job.status != "canceling":
            job.status = "canceling"
            self.append_log(job, "[系统] 已请求终止，正在安全停止…")
        self._terminate(job)
        self._persist(job, force=True)
        return job.to_dict()

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is not None:
            return job.to_dict()
        return self.db.get_job(job_id) if self.db is not None else None

    def get_live(self, job_id: str) -> ManagedJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock:
            live = sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)
            live_dicts = [j.to_dict() for j in live]
        seen = {j["job_id"] for j in live_dicts}
        stored: list[dict[str, Any]] = []
        if self.db is not None:
            try:
                stored = [j for j in self.db.list_jobs(limit=limit + len(seen)) if j["job_id"] not in seen]
            except Exception as exc:
                logger.warning("读取任务历史失败: %s", exc)
        merged = live_dicts + stored
        # Active first, then newest first.
        active = [j for j in merged if j["status"] in ACTIVE_STATUSES]
        rest = sorted((j for j in merged if j["status"] not in ACTIVE_STATUSES), key=lambda j: j["started_at"], reverse=True)
        return (active + rest)[:limit]

    def wait(self, job_id: str, timeout: float = 10.0) -> dict[str, Any] | None:
        """Block until a job finishes (used by tests and the CLI)."""
        with self._lock:
            thread = self._threads.get(job_id)
        if thread is not None:
            thread.join(timeout)
        return self.get(job_id)

    def shutdown(self, timeout: float = 3.0) -> None:
        with self._lock:
            jobs = [j for j in self._jobs.values() if j.active]
        for job in jobs:
            job.cancel_event.set()
            self._terminate(job)
        deadline = time.monotonic() + timeout
        with self._lock:
            threads = list(self._threads.values())
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        for job in jobs:
            if job.active:
                job.status = "interrupted"
                job.error = job.error or "工作台关闭，任务被中断"
                job.finished_at = now_iso()
                self._persist(job, force=True)
