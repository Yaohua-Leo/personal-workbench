"""Round-3 robustness: background jobs, LLM retry, single-instance locks, rotating logs."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from workbench.config import Settings
from workbench.db import SCHEMA_VERSION, WorkbenchDB
from workbench.instance_lock import (
    SCHEDULER_LOCK,
    WECHAT_WATCHER_LOCK,
    AlreadyRunningError,
    InstanceLock,
)
from workbench.jobs import JobConflictError, JobManager
from workbench.llm_client import (
    OpenAICompatClient,
    RetryPolicy,
    call_with_retry,
    is_retryable_error,
    retry_after_seconds,
)
from workbench.logging_setup import configure_logging, redact_secrets, register_secret
from workbench.progress import OperationCanceled
from workbench.runtime import WorkbenchRuntime
from workbench.web import TOKEN_HEADER, create_app

SECRET_KEY = "sk-unit-test-secret-1234567890"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
        _env_file=None,
        project_root=tmp_path,
        workbench_db_path=tmp_path / "data" / "workbench.db",
        wechat_digest_dir=tmp_path / "output" / "wechat_digests",
        creator_report_dir=tmp_path / "output" / "creator_reports",
        audio_cache_dir=tmp_path / "data" / "audio_cache",
        log_dir=tmp_path / "output" / "logs",
        llm_base_url="https://api.example.com/v1",
        llm_api_key=SECRET_KEY,
        llm_model="test-model",
        wechat_my_names="Leo",
        wechat_listen_chats="R!co.",
    )
    base.update(overrides)
    return Settings(**base)


def _wait_status(fetch, statuses: set[str], timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    job: dict[str, Any] = {}
    while time.monotonic() < deadline:
        job = fetch()
        if job and job.get("status") in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job did not reach {statuses}: {job}")


# --------------------------------------------------------------------------- schema / persistence


def test_schema_version_and_jobs_table_migrates_old_database(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    # Simulate a pre-round-3 database: tables exist, no jobs table, user_version 0.
    legacy = WorkbenchDB(path)
    with legacy.connect() as conn:
        from workbench.db import SCHEMA_SQL

        conn.executescript(SCHEMA_SQL)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    db = WorkbenchDB(path)
    db.init_schema()
    db.init_schema()  # idempotent
    assert db.schema_version() == SCHEMA_VERSION >= 1
    with sqlite3.connect(path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "jobs" in names


def test_job_rows_roundtrip_mark_interrupted_and_prune(tmp_path: Path) -> None:
    db = WorkbenchDB(tmp_path / "w.db")
    db.init_schema()
    for i in range(6):
        db.save_job(
            {
                "job_id": f"j{i}",
                "kind": "analyze",
                "title": f"t{i}",
                "status": "succeeded",
                "started_at": f"2026-12-01T10:0{i}:00+08:00",
                "result": {"n": i},
                "logs": ["a", "b"],
                "progress": {"current": 1, "total": 2, "text": "half"},
            }
        )
    db.save_job({"job_id": "live", "kind": "crawl", "title": "c", "status": "running", "started_at": "2026-12-01T09:00:00+08:00"})
    got = db.get_job("j3")
    assert got and got["result"] == {"n": 3} and got["progress"]["total"] == 2 and got["logs"] == ["a", "b"]

    assert db.mark_interrupted_jobs() == 1
    live = db.get_job("live")
    assert live["status"] == "interrupted" and live["finished_at"] and "中断" in live["error"]

    removed = db.prune_jobs(keep=3)
    assert removed == 4
    remaining = {j["job_id"] for j in db.list_jobs(limit=50)}
    assert remaining == {"j5", "j4", "j3"}


def test_job_manager_marks_previous_running_jobs_interrupted(tmp_path: Path) -> None:
    db = WorkbenchDB(tmp_path / "w.db")
    mgr = JobManager(db)
    gate = threading.Event()
    job = mgr.submit("analyze", "slow", lambda ctx: gate.wait(5) and {})
    assert db.get_job(job["job_id"])["status"] == "running"

    # A new process starts while the old one "crashed" mid-job.
    mgr2 = JobManager(db)
    assert mgr2.interrupted_on_start == 1
    listed = mgr2.list(limit=5)
    assert listed[0]["job_id"] == job["job_id"] and listed[0]["status"] == "interrupted"
    gate.set()


# --------------------------------------------------------------------------- job manager


def test_job_progress_success_and_persisted_history(tmp_path: Path) -> None:
    db = WorkbenchDB(tmp_path / "w.db")
    mgr = JobManager(db)

    def work(ctx):
        for i in range(3):
            ctx.progress(i, 3, f"step {i}")
            ctx.log(f"line {i} api_key={SECRET_KEY}")
        return {"ok": True}

    job = mgr.submit("analyze", "demo", work)
    final = mgr.wait(job["job_id"])
    assert final["status"] == "succeeded"
    assert final["result"] == {"ok": True}
    assert final["progress"]["current"] == final["progress"]["total"] == 3
    stored = db.get_job(job["job_id"])
    assert stored["status"] == "succeeded" and stored["result"] == {"ok": True}
    assert all(SECRET_KEY not in line for line in stored["logs"])  # logs are redacted before storage


def test_job_failure_records_error(tmp_path: Path) -> None:
    mgr = JobManager(WorkbenchDB(tmp_path / "w.db"))

    def boom(ctx):
        raise ValueError("模型返回异常")

    final = mgr.wait(mgr.submit("analyze", "x", boom)["job_id"])
    assert final["status"] == "failed" and "模型返回异常" in final["error"]


def test_concurrency_limits_and_dedupe(tmp_path: Path) -> None:
    mgr = JobManager(WorkbenchDB(tmp_path / "w.db"))
    gate = threading.Event()
    first = mgr.submit("transcribe", "batch", lambda ctx: gate.wait(5) and {})
    with pytest.raises(JobConflictError) as info:
        mgr.submit("transcribe_post", "single", lambda ctx: {})  # same ASR group
    assert first["job_id"] in str(info.value)

    a = mgr.submit("analyze", "p1", lambda ctx: gate.wait(5) and {}, dedupe_key="analyze:1")
    again = mgr.submit("analyze", "p1", lambda ctx: {}, dedupe_key="analyze:1")
    assert again["job_id"] == a["job_id"] and again["deduplicated"] is True

    with mgr._lock:
        pass
    crawl_job, _ = mgr.register("crawl", "c1")
    with pytest.raises(JobConflictError):
        mgr.register("crawl", "c2")
    mgr.finish(crawl_job, "succeeded")
    mgr.register("crawl", "c3")  # slot freed
    gate.set()


def test_cooperative_cancel(tmp_path: Path) -> None:
    mgr = JobManager(WorkbenchDB(tmp_path / "w.db"))
    started = threading.Event()

    def loop(ctx):
        started.set()
        for _ in range(500):
            ctx.check_cancel()
            time.sleep(0.01)
        return {"done": True}

    job = mgr.submit("profile", "loop", loop)
    started.wait(2)
    resp = mgr.cancel(job["job_id"])
    assert resp["status"] == "canceling"
    final = mgr.wait(job["job_id"])
    assert final["status"] == "canceled"
    assert mgr.cancel(job["job_id"])["status"] == "canceled"  # idempotent
    with pytest.raises(KeyError):
        mgr.cancel("nope")


def test_cancel_terminates_subprocess(tmp_path: Path) -> None:
    mgr = JobManager(WorkbenchDB(tmp_path / "w.db"))
    attached = threading.Event()

    def run_proc(ctx):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        ctx.attach_process(proc)
        attached.set()
        proc.wait()
        ctx.check_cancel()
        return {}

    job = mgr.submit("crawl", "sleep", run_proc)
    attached.wait(5)
    mgr.cancel(job["job_id"])
    final = mgr.wait(job["job_id"], timeout=10)
    assert final["status"] == "canceled"


def test_runtime_batch_transcribe_is_cancellable(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    cid = db.upsert_creator(platform="bili", creator_uid="u1", name="博主")
    for i in range(5):
        db.upsert_creator_post(
            creator_id=cid, platform="bili", post_uid=f"v{i}", title=f"视频{i}",
            post_url=f"https://www.bilibili.com/video/{i}", media_type="video",
        )
    calls: list[int] = []
    first_done = threading.Event()
    release = threading.Event()

    def fake_transcribe(db_, settings_, post_id, force=False):
        calls.append(post_id)
        first_done.set()
        release.wait(5)
        return {"post_id": post_id, "chars": 10}

    import workbench.video_asr as asr

    monkeypatch.setattr(asr, "transcribe_post", fake_transcribe)
    rt = WorkbenchRuntime(settings, db)
    job = rt.start_transcribe_batch_job(limit=10)
    first_done.wait(5)
    with pytest.raises(JobConflictError):
        rt.start_transcribe_batch_job(limit=10)  # only one transcribe batch at a time
    rt.cancel_job(job["job_id"])
    release.set()
    final = rt.jobs.wait(job["job_id"])
    assert final["status"] == "canceled"
    assert final["result"]["canceled"] is True
    assert final["result"]["processed"] == 1 and final["result"]["checked"] == 5
    assert len(calls) == 1


# --------------------------------------------------------------------------- async web endpoints


class _Summarizer:
    def summarize(self, grouped_prompt: str):
        return {"high_priority": [{"chat_name": "R!co.", "action_item": "评审"}], "summaries": [{"chat_name": "R!co.", "summary": "ok"}]}


class _Analyzer:
    model = "mock"

    def complete_json(self, *, system_prompt: str, user_prompt: str, temperature: float = 0.2):
        return {
            "title_hook": "Hook",
            "core_thesis": "论点",
            "narrative_structure": "三段",
            "emotional_value": "干货",
            "comment_pain_points": ["求链接"],
            "topic_distribution": {"技术": 1},
            "posting_cadence": "周更",
            "hit_vs_flop_insights": "实操好",
        }


def _client(tmp_path: Path):
    settings = _settings(tmp_path)
    app = create_app(settings, summarizer=_Summarizer(), analyzer_llm=_Analyzer())
    client = TestClient(app, base_url="http://127.0.0.1:8765", headers={TOKEN_HEADER: app.state.api_token})
    return settings, app, client


def test_async_endpoints_return_job_and_complete(tmp_path: Path) -> None:
    settings, app, client = _client(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.insert_wechat_message(chat_name="R!co.", sender="A", content="@Leo 下午评审", msg_uid="m1", received_at="2026-12-01T10:00:00+08:00")
    cid = db.upsert_creator(platform="bili", creator_uid="u1", name="博主")
    pid = db.upsert_creator_post(creator_id=cid, platform="bili", post_uid="v1", title="实操", content="正文", likes_count=10)

    def job_of(resp) -> dict[str, Any]:
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["job_id"] and body["status"] in ("running", "succeeded")
        return _wait_status(lambda: client.get(f"/api/jobs/{body['job_id']}").json(), {"succeeded", "failed"})

    digest = job_of(client.post("/api/digests/run", json={"background": True}))
    assert digest["status"] == "succeeded" and digest["kind"] == "digest"
    assert digest["result"]["high_priority"][0]["action_item"] == "评审"
    assert digest["result"]["digest_id"]

    analyze = job_of(client.post(f"/api/posts/{pid}/analyze", json={"background": True}))
    assert analyze["status"] == "succeeded" and analyze["result"]["title_hook"] == "Hook"

    profile = job_of(client.post(f"/api/creators/{cid}/profile", json={"background": True}))
    assert profile["status"] == "succeeded" and profile["result"]["creator_name"] == "博主"

    jobs = client.get("/api/jobs").json()["jobs"]
    kinds = {j["kind"] for j in jobs}
    assert {"digest", "analyze", "profile"} <= kinds
    assert all("progress" in j and "cancellable" in j for j in jobs)

    # Sync behaviour is unchanged for existing callers.
    dry = client.post("/api/digests/run", json={"dry_run": True, "background": True}).json()
    assert "job_id" not in dry and dry["dry_run"] is True

    assert client.post("/api/posts/999/analyze", json={"background": True}).status_code == 404
    assert client.get("/api/jobs/doesnotexist").status_code == 404


def test_async_transcribe_endpoint_and_conflict(tmp_path: Path, monkeypatch) -> None:
    settings, app, client = _client(tmp_path)
    db = WorkbenchDB(settings.db_file)
    cid = db.upsert_creator(platform="bili", creator_uid="u1", name="博主")
    pid = db.upsert_creator_post(creator_id=cid, platform="bili", post_uid="v1", title="视频", post_url="https://b23.tv/x", media_type="video")
    gate = threading.Event()

    def fake(db_, settings_, post_id, force=False):
        gate.wait(5)
        return {"post_id": post_id, "chars": 3, "source": "subtitle"}

    import workbench.runtime as runtime_mod

    monkeypatch.setattr(runtime_mod, "transcribe_post", fake)
    first = client.post(f"/api/posts/{pid}/transcribe", json={"background": True}).json()
    dup = client.post(f"/api/posts/{pid}/transcribe", json={"background": True}).json()
    assert dup["job_id"] == first["job_id"]
    conflict = client.post("/api/transcribe/batch", json={"limit": 5})
    assert conflict.status_code == 409 and "转写" in conflict.json()["detail"]
    gate.set()
    final = _wait_status(lambda: client.get(f"/api/jobs/{first['job_id']}").json(), {"succeeded"})
    assert final["result"]["chars"] == 3

    # cancel endpoint on a finished job is a harmless no-op
    assert client.post(f"/api/jobs/{first['job_id']}/cancel").json()["status"] == "succeeded"


# --------------------------------------------------------------------------- LLM retry

_REQ = httpx.Request("POST", "https://api.example.com/v1/chat/completions")


def _status_error(cls, status: int, headers: dict[str, str] | None = None):
    resp = httpx.Response(status, request=_REQ, headers=headers or {})
    return cls(f"HTTP {status}", response=resp, body=None)


class _FakeCompletions:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.outcomes.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _ok(content: str = '{"a": 1}'):
    from types import SimpleNamespace

    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _fake_client(outcomes):
    from types import SimpleNamespace

    completions = _FakeCompletions(outcomes)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


def test_llm_retries_transient_errors_with_backoff() -> None:
    client, completions = _fake_client(
        [
            openai.APITimeoutError(request=_REQ),
            openai.APIConnectionError(request=_REQ),
            _status_error(openai.InternalServerError, 503),
            _ok(),
        ]
    )
    sleeps: list[float] = []
    llm = OpenAICompatClient(
        api_key="", base_url="", model="m", client=client,
        retry=RetryPolicy(max_retries=3, base_delay=1.0, max_delay=8.0), sleep=sleeps.append,
    )
    assert llm.complete_json(system_prompt="s", user_prompt="u") == {"a": 1}
    assert len(completions.calls) == 4
    assert len(sleeps) == 3
    # equal jitter: attempt n waits within [d/2, d] where d = base * 2^(n-1)
    for n, delay in enumerate(sleeps, start=1):
        ceiling = min(8.0, 1.0 * 2 ** (n - 1))
        assert ceiling / 2 <= delay <= ceiling


def test_llm_respects_retry_after_and_gives_up() -> None:
    client, completions = _fake_client(
        [_status_error(openai.RateLimitError, 429, {"retry-after": "7"})] * 3
    )
    sleeps: list[float] = []
    llm = OpenAICompatClient(
        api_key="", base_url="", model="m", client=client,
        retry=RetryPolicy(max_retries=2, base_delay=0.5, max_delay=10.0), sleep=sleeps.append,
    )
    with pytest.raises(openai.RateLimitError):
        llm.complete_json(system_prompt="s", user_prompt="u")
    assert len(completions.calls) == 3
    assert sleeps == [7.0, 7.0]


@pytest.mark.parametrize(
    "exc",
    [
        _status_error(openai.AuthenticationError, 401),
        _status_error(openai.PermissionDeniedError, 403),
        _status_error(openai.NotFoundError, 404),
        _status_error(openai.UnprocessableEntityError, 422),
    ],
)
def test_llm_does_not_retry_auth_or_validation_errors(exc) -> None:
    client, completions = _fake_client([exc, _ok()])
    sleeps: list[float] = []
    llm = OpenAICompatClient(api_key="", base_url="", model="m", client=client, retry=RetryPolicy(max_retries=5), sleep=sleeps.append)
    with pytest.raises(type(exc)):
        llm.complete_json(system_prompt="s", user_prompt="u")
    assert len(completions.calls) == 1 and sleeps == []


def test_llm_response_format_fallback_still_works_with_retry() -> None:
    bad = _status_error(openai.BadRequestError, 400)
    bad = openai.BadRequestError("response_format json_object not supported", response=bad.response, body=None)
    client, completions = _fake_client([bad, openai.APITimeoutError(request=_REQ), _ok('{"b": 2}')])
    sleeps: list[float] = []
    llm = OpenAICompatClient(api_key="", base_url="", model="m", client=client, retry=RetryPolicy(max_retries=2, base_delay=0.1), sleep=sleeps.append)
    assert llm.complete_json(system_prompt="s", user_prompt="u") == {"b": 2}
    assert "response_format" in completions.calls[0] and "response_format" not in completions.calls[-1]
    assert len(sleeps) == 1


def test_retry_helpers_and_settings_wiring(tmp_path: Path) -> None:
    assert is_retryable_error(_status_error(openai.InternalServerError, 500))
    assert is_retryable_error(_status_error(openai.APIStatusError, 408))
    assert not is_retryable_error(_status_error(openai.BadRequestError, 400))
    assert not is_retryable_error(ValueError("x"))
    assert retry_after_seconds(_status_error(openai.RateLimitError, 429, {"retry-after-ms": "1500"})) == 1.5
    assert retry_after_seconds(_status_error(openai.RateLimitError, 429)) is None
    with pytest.raises(OSError):
        call_with_retry(lambda: (_ for _ in ()).throw(OSError("x")), RetryPolicy(max_retries=3), sleep=lambda _s: None)

    s = _settings(tmp_path, llm_max_retries=5, llm_retry_base_seconds=0.25, llm_retry_max_seconds=4, llm_timeout_seconds=33)
    client = OpenAICompatClient.from_settings(s)
    assert client.retry == RetryPolicy(max_retries=5, base_delay=0.25, max_delay=4.0)
    assert client.client.max_retries == 0  # the SDK must not double-retry
    assert client.client.timeout == 33


def test_env_example_documents_new_keys() -> None:
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    for key in ("LLM_MAX_RETRIES", "LLM_RETRY_BASE_SECONDS", "LLM_RETRY_MAX_SECONDS", "LLM_TIMEOUT_SECONDS", "LOG_DIR", "JOB_HISTORY_LIMIT"):
        assert f"{key}=" in text


def test_pyproject_declares_runtime_deps_and_windows_markers() -> None:
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"psutil>=' in text and '"httpx>=' in text
    assert "wxauto4>=41.1.7; sys_platform == 'win32'" in text
    assert "winotify>=1.1.0; sys_platform == 'win32'" in text


# --------------------------------------------------------------------------- single-instance locks


@pytest.fixture()
def other_process():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _write_foreign_lock(lock_dir: Path, name: str, pid: int, **extra: Any) -> Path:
    lock_dir.mkdir(parents=True, exist_ok=True)
    path = lock_dir / f"{name}.lock"
    import psutil

    payload = {"pid": pid, "create_time": psutil.Process(pid).create_time() if psutil.pid_exists(pid) else None, "owner": "bat 2", "started_at": "2026-12-01T09:00:00+08:00"}
    payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_instance_lock_basic_and_same_process_reentry(tmp_path: Path) -> None:
    lock = InstanceLock(WECHAT_WATCHER_LOCK, tmp_path, owner="t").acquire()
    info = json.loads((tmp_path / "wechat-watcher.lock").read_text(encoding="utf-8"))
    assert info["pid"] == os.getpid()
    with pytest.raises(AlreadyRunningError) as err:
        InstanceLock(WECHAT_WATCHER_LOCK, tmp_path).acquire()
    assert f"已在运行 (PID {os.getpid()}" in str(err.value)
    lock.release()
    assert not (tmp_path / "wechat-watcher.lock").exists()
    with InstanceLock(WECHAT_WATCHER_LOCK, tmp_path):
        pass


def test_instance_lock_blocks_live_foreign_process(tmp_path: Path, other_process) -> None:
    _write_foreign_lock(tmp_path, SCHEDULER_LOCK, other_process.pid)
    with pytest.raises(AlreadyRunningError) as err:
        InstanceLock(SCHEDULER_LOCK, tmp_path).acquire()
    assert f"PID {other_process.pid}" in str(err.value) and "定时简报服务已在运行" in str(err.value)


def test_instance_lock_clears_stale_and_recycled_pid(tmp_path: Path, other_process) -> None:
    other_process.kill()
    other_process.wait()
    path = _write_foreign_lock(tmp_path, SCHEDULER_LOCK, other_process.pid)
    lock = InstanceLock(SCHEDULER_LOCK, tmp_path).acquire()
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    lock.release()

    # PID exists but belongs to a different (newer) process -> stale too.
    _write_foreign_lock(tmp_path, SCHEDULER_LOCK, os.getppid(), create_time=1.0)
    InstanceLock(SCHEDULER_LOCK, tmp_path).acquire().release()

    # Corrupt lock file is treated as stale.
    (tmp_path / "scheduler.lock").write_text("garbage", encoding="utf-8")
    InstanceLock(SCHEDULER_LOCK, tmp_path).acquire().release()


def test_scheduler_service_refuses_when_already_running(tmp_path: Path, other_process, monkeypatch) -> None:
    import workbench.scheduler as sched

    settings = _settings(tmp_path)
    _write_foreign_lock(settings.lock_dir, WECHAT_WATCHER_LOCK, other_process.pid)
    called = []
    monkeypatch.setattr(sched, "_run_scheduler_service_locked", lambda *a, **k: called.append(1))
    with pytest.raises(AlreadyRunningError):
        sched.run_scheduler_service(settings, with_wechat=True)
    assert called == []
    # Scheduler lock was rolled back, so the plain scheduler still starts.
    sched.run_scheduler_service(settings, with_wechat=False)
    assert called == [1]
    assert not (settings.lock_dir / "scheduler.lock").exists()


def test_dashboard_runtime_respects_locks(tmp_path: Path, other_process, monkeypatch) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    client = TestClient(app, base_url="http://127.0.0.1:8765", headers={TOKEN_HEADER: app.state.api_token})
    _write_foreign_lock(settings.lock_dir, SCHEDULER_LOCK, other_process.pid)
    _write_foreign_lock(settings.lock_dir, WECHAT_WATCHER_LOCK, other_process.pid)

    res = client.post("/api/scheduler/start", json={})
    assert res.status_code == 409 and f"PID {other_process.pid}" in res.json()["detail"]
    res = client.post("/api/wechat/watch/start", json={"chats": ["R!co."]})
    assert res.status_code == 409 and "微信监听已在运行" in res.json()["detail"]

    jobs = client.get("/api/jobs").json()
    assert jobs["scheduler"]["external"]["pid"] == other_process.pid
    assert jobs["wechat_watcher"]["external"]["pid"] == other_process.pid

    # Once the other process is gone, the dashboard can take over the scheduler.
    other_process.kill()
    other_process.wait()
    res = client.post("/api/scheduler/start", json={"sync_minutes": 0})
    assert res.status_code == 200 and res.json()["running"] is True
    assert client.post("/api/scheduler/stop").json()["running"] is False
    assert not (settings.lock_dir / "scheduler.lock").exists()


def test_dashboard_watcher_takes_and_releases_lock(tmp_path: Path, monkeypatch) -> None:
    import workbench.runtime as runtime_mod

    class FakeWatcher:
        def __init__(self, db, chats, **kw):
            self.chats = chats
            self._stop = threading.Event()

        def start_listening(self):
            pass

        def wait_until_stopped(self):
            self._stop.wait(5)

        def stop(self):
            self._stop.set()

    monkeypatch.setattr(runtime_mod, "WeChatWatcher", FakeWatcher)
    settings = _settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    rt = WorkbenchRuntime(settings, db)
    assert rt.start_wechat_watcher(["R!co."])["running"] is True
    assert (settings.lock_dir / "wechat-watcher.lock").exists()
    # A second runtime in the same process (or bat 2) is refused.
    with pytest.raises(AlreadyRunningError):
        WorkbenchRuntime(settings, db).start_wechat_watcher(["R!co."])
    rt.stop_wechat_watcher()
    assert not (settings.lock_dir / "wechat-watcher.lock").exists()


def test_cli_wechat_watch_reports_already_running(tmp_path: Path, other_process, monkeypatch, capsys) -> None:
    from workbench import cli

    monkeypatch.setenv("WORKBENCH_DB_PATH", str(tmp_path / "data" / "workbench.db"))
    monkeypatch.setenv("WECHAT_LISTEN_CHATS", "R!co.")
    _write_foreign_lock(tmp_path / "data" / "locks", WECHAT_WATCHER_LOCK, other_process.pid)

    def must_not_run(*a, **k):
        raise AssertionError("watcher must not start")

    monkeypatch.setattr(cli.WeChatWatcher, "run_forever", must_not_run)
    assert cli.main(["wechat-watch"]) == 3
    assert f"已在运行 (PID {other_process.pid}" in capsys.readouterr().out


# --------------------------------------------------------------------------- logging


def test_rotating_log_file_utf8_and_redaction(tmp_path: Path) -> None:
    log_dir = tmp_path / "output" / "logs"
    path = configure_logging(log_dir, max_bytes=64 * 1024, backup_count=5, console=False, secrets=["my-plain-secret-value"])
    assert path == log_dir / "workbench.log"
    root = logging.getLogger()
    handlers = [h for h in root.handlers if isinstance(h, RotatingFileHandler)]
    assert len(handlers) == 1 and handlers[0].maxBytes == 64 * 1024 and handlers[0].backupCount == 5

    log = logging.getLogger("workbench.test")
    log.info("中文日志 key=%s", SECRET_KEY)
    log.info("Authorization: Bearer abcdefghijklmnop123")
    log.info("cookies=a1=xyz123; web_session=040069b2abc")
    log.info("plain secret my-plain-secret-value here")
    try:
        raise RuntimeError(f"boom {SECRET_KEY}")
    except RuntimeError:
        log.exception("失败")
    for h in handlers:
        h.flush()
    text = path.read_text(encoding="utf-8")
    assert "中文日志" in text and "失败" in text
    assert SECRET_KEY not in text
    assert "abcdefghijklmnop123" not in text
    assert "040069b2abc" not in text and "xyz123" not in text
    assert "my-plain-secret-value" not in text

    # configure again -> still exactly one file handler (idempotent), and rotation works.
    configure_logging(log_dir, max_bytes=64 * 1024, backup_count=2, console=False)
    handlers = [h for h in root.handlers if isinstance(h, RotatingFileHandler)]
    assert len(handlers) == 1
    for _ in range(3000):
        log.info("x" * 80)
    handlers[0].flush()
    assert (log_dir / "workbench.log.1").exists()
    assert not (log_dir / "workbench.log.3").exists()


def test_redact_secrets_patterns() -> None:
    register_secret("registered-secret-xyz")
    out = redact_secrets(
        'api_key="sk-abcdefghijklmnop" token=abc123456 X-Workbench-Token: qwertyuiop registered-secret-xyz WEWE_AUTH_CODE=1234567890abcdef'
    )
    for leaked in ("sk-abcdefghijklmnop", "abc123456", "qwertyuiop", "registered-secret-xyz", "1234567890abcdef"):
        assert leaked not in out
    assert redact_secrets("正常的中文日志，没有密钥") == "正常的中文日志，没有密钥"


def test_cli_writes_log_file(tmp_path: Path, monkeypatch) -> None:
    from workbench import cli

    log_dir = tmp_path / "logs-cli"
    monkeypatch.setenv("LOG_DIR", str(log_dir))
    monkeypatch.setenv("WORKBENCH_DB_PATH", str(tmp_path / "cli.db"))
    assert cli.main(["init-db"]) == 0
    logging.getLogger("workbench.x").info("hello-log")
    for h in logging.getLogger().handlers:
        h.flush()
    assert "hello-log" in (log_dir / "workbench.log").read_text(encoding="utf-8")


def test_operation_canceled_from_pipeline_hooks(tmp_path: Path) -> None:
    from workbench.creator_analyzer import analyze_post

    settings = _settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    cid = db.upsert_creator(platform="bili", creator_uid="u1", name="博主")
    pid = db.upsert_creator_post(creator_id=cid, platform="bili", post_uid="v1", title="t")
    with pytest.raises(OperationCanceled):
        analyze_post(db, settings, pid, llm=_Analyzer(), should_cancel=lambda: True)
    assert db.get_creator_post(pid).get("analysis_id") in (None, 0, "")
