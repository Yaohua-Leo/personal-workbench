"""Regression tests for the 5 high-impact bug fixes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import workbench.llm_client as llm_client_mod
from workbench.config import Settings
from workbench.db import WorkbenchDB
from workbench.llm_client import OpenAICompatClient, is_local_llm_url
from workbench.web import TOKEN_HEADER, create_app
from workbench.wechat_digest import OpenAICompatSummarizer, filter_noise_messages, run_hourly_digest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
        _env_file=None,
        project_root=tmp_path,
        workbench_db_path=tmp_path / "data" / "workbench.db",
        wechat_digest_dir=tmp_path / "output" / "wechat_digests",
        creator_report_dir=tmp_path / "output" / "creator_reports",
        audio_cache_dir=tmp_path / "data" / "audio_cache",
        log_dir=tmp_path / "output" / "logs",
        llm_base_url="https://api.example.com/v1",
        llm_api_key="test-key",
        llm_model="test-model",
        wechat_my_names="Leo",
    )
    base.update(overrides)
    return Settings(**base)


def test_api_wechat_messages_returns_newest_first(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()

    for i in range(15):
        chat = "研发群" if i % 2 == 0 else "产品群"
        db.insert_wechat_message(
            chat_name=chat,
            sender=f"user{i}",
            content=f"msg-{i:02d}",
            msg_uid=f"m{i}",
            received_at=f"2026-12-01T10:{i:02d}:00+08:00",
        )

    # Mark the newest message (m14) as summarized=1 so we can also test include_summarized=false.
    with db.connect() as conn:
        conn.execute("UPDATE wechat_messages SET summarized = 1 WHERE msg_uid = 'm14'")

    client = TestClient(app, base_url="http://127.0.0.1:8765", headers={TOKEN_HEADER: app.state.api_token})

    res = client.get("/api/wechat/messages?limit=5")
    assert res.status_code == 200
    uids = [m["msg_uid"] for m in res.json()["messages"]]
    assert uids == ["m14", "m13", "m12", "m11", "m10"]

    pending_res = client.get("/api/wechat/messages?include_summarized=false&limit=3")
    assert pending_res.status_code == 200
    assert [m["msg_uid"] for m in pending_res.json()["messages"]] == ["m13", "m12", "m11"]

    chat_res = client.get("/api/wechat/messages?chat_name=研发群&limit=3")
    assert chat_res.status_code == 200
    assert [m["msg_uid"] for m in chat_res.json()["messages"]] == ["m14", "m12", "m10"]

    window_res = client.get(
        "/api/wechat/messages",
        params={"since": "2026-12-01T10:05:00+08:00", "until": "2026-12-01T10:10:00+08:00", "limit": 10},
    )
    assert window_res.status_code == 200
    assert [m["msg_uid"] for m in window_res.json()["messages"]] == ["m9", "m8", "m7", "m6", "m5"]


def test_denoise_preserves_normal_invite_and_media_placeholders() -> None:
    msgs = [
        {"id": 1, "msg_type": "text", "content": "老板邀请你明天下午2点开评审会"},
        {"id": 2, "msg_type": "text", "content": "已发会议邀请，请查收"},
        {"id": 3, "msg_type": "image", "content": "[图片]"},
        {"id": 4, "msg_type": "video", "content": "[视频]"},
        {"id": 5, "msg_type": "text", "content": "[图片]"},
        {"id": 6, "msg_type": "text", "content": "[视频]"},
        {"id": 7, "msg_type": "text", "content": "[微笑]"},
        {"id": 8, "msg_type": "text", "content": "[捂脸]"},
        {"id": 9, "msg_type": "emotion", "content": "动画表情"},
        {"id": 10, "msg_type": "text", "content": '张三邀请"李四"加入了群聊'},
        {"id": 11, "msg_type": "text", "content": '你邀请"李四"加入群聊'},
        {"id": 12, "msg_type": "text", "content": "收到！"},
        {"id": 13, "msg_type": "system", "content": "王五撤回了一条消息"},
    ]
    kept, noise = filter_noise_messages(msgs, my_names=["Leo"])
    assert [m["id"] for m in kept] == [1, 2, 3, 4, 5, 6]
    assert [m["id"] for m in noise] == [7, 8, 9, 10, 11, 12, 13]


def test_local_ollama_allows_empty_api_key_and_remote_still_requires_key(tmp_path: Path, monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    class FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(kwargs)
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **_: None))

    monkeypatch.setattr(llm_client_mod, "OpenAI", FakeOpenAI)

    for local_url in (
        "http://127.0.0.1:11434/v1",
        "http://localhost:11434/v1",
        "http://[::1]:11434/v1",
    ):
        assert is_local_llm_url(local_url) is True
        settings = _make_settings(tmp_path, llm_base_url=local_url, llm_api_key="")
        client = OpenAICompatClient.from_settings(settings)
        assert captured[-1]["api_key"] == "ollama"
        assert captured[-1]["base_url"] == local_url
        assert client.model == "test-model"

        OpenAICompatSummarizer(api_key="", base_url=local_url, model="qwen2.5:14b")
        assert captured[-1]["api_key"] == "ollama"

    for remote_url in (
        "https://api.openai.com/v1",
        "https://evil.example/127.0.0.1/v1",
    ):
        assert is_local_llm_url(remote_url) is False
        settings = _make_settings(tmp_path, llm_base_url=remote_url, llm_api_key="")
        with pytest.raises(ValueError, match="LLM_API_KEY"):
            OpenAICompatClient.from_settings(settings)
        with pytest.raises(ValueError, match="LLM_API_KEY"):
            OpenAICompatSummarizer(api_key="", base_url=remote_url, model="gpt-4o-mini")


def test_hourly_digest_respects_llm_timeout_above_60s(tmp_path: Path, monkeypatch) -> None:
    import workbench.wechat_digest as wd

    settings = _make_settings(tmp_path, llm_timeout_seconds=120.0)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    db.insert_wechat_message(
        chat_name="研发群",
        sender="Alice",
        content="@Leo 请确认发布窗口",
        msg_uid="msg-timeout-1",
        received_at="2026-12-01T10:05:00+08:00",
    )

    recorded_timeouts: list[float] = []

    class FakeSummarizer:
        def __init__(self, *, timeout: float = 90.0, **kwargs: Any) -> None:
            recorded_timeouts.append(timeout)

        def summarize(self, grouped_prompt: str) -> dict[str, list[dict[str, Any]]]:
            return {
                "high_priority": [],
                "summaries": [{"chat_name": "研发群", "message_count": 1, "summary": "确认发布窗口"}],
            }

    monkeypatch.setattr(wd, "OpenAICompatSummarizer", FakeSummarizer)
    res = run_hourly_digest(db, settings, notify=False)
    assert res.skipped is False
    assert recorded_timeouts == [120.0]


def test_frontend_safe_url_transcribe_force_and_polling_recovery() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")

    app_js_path = PROJECT_ROOT / "src" / "workbench" / "static" / "app.js"
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const code = fs.readFileSync(process.argv[1], "utf8");
const elements = new Map();
function makeEl(id) {
  const el = {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    _wbHtml: null,
    children: [],
    style: { setProperty() {} },
    classList: {
      _set: new Set(),
      add(...xs) { xs.forEach((x) => this._set.add(x)); },
      remove(...xs) { xs.forEach((x) => this._set.delete(x)); },
      toggle(x, force) {
        if (force === undefined) {
          if (this._set.has(x)) this._set.delete(x);
          else this._set.add(x);
        } else if (force) {
          this._set.add(x);
        } else {
          this._set.delete(x);
        }
      },
      contains(x) { return this._set.has(x); },
    },
    appendChild(child) { this.children.push(child); return child; },
    addEventListener() {},
    remove() {},
    get firstElementChild() { return this.children[0] || null; },
    setAttribute() {},
    removeAttribute() {},
    toggleAttribute() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
  return el;
}

let timerId = 0;
const scheduledTimers = [];
let fetchImpl = async () => ({ ok: true, json: async () => ({}) });

const doc = {
  readyState: "loading",
  documentElement: { dataset: { theme: "dark" } },
  body: { classList: makeEl("body").classList },
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  },
  querySelector(sel) {
    if (sel === 'meta[name="wb-token"]') return { content: "test-token" };
    return null;
  },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement(tag) { return makeEl(tag); },
};

const sandbox = {
  console,
  URL,
  CSS: { escape: (x) => String(x) },
  document: doc,
  window: {
    location: { origin: "http://127.0.0.1:8765" },
    matchMedia: () => ({ matches: true }),
    addEventListener() {},
    scrollTo() {},
  },
  location: { hash: "" },
  history: { replaceState() {} },
  localStorage: { getItem: () => null, setItem() {} },
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  requestAnimationFrame: (fn) => fn(0),
  fetch: (...args) => fetchImpl(...args),
  setTimeout(fn, delay) {
    const id = ++timerId;
    scheduledTimers.push({ id, fn, delay });
    return id;
  },
  clearTimeout() {},
  setInterval() { return 1; },
};

vm.runInNewContext(
  code + "\n;globalThis.__exports = { state, safeUrl, postCard, doTranscribe, scheduleJobPolling, loadRuntimeJobs };",
  sandbox
);

const { state, safeUrl, postCard, doTranscribe, scheduleJobPolling, loadRuntimeJobs } = sandbox.__exports;

// 1. safeUrl rejects empty, relative, protocol-relative, and non-http(s) URLs
assert.strictEqual(safeUrl(""), "");
assert.strictEqual(safeUrl("   "), "");
assert.strictEqual(safeUrl("/relative"), "");
assert.strictEqual(safeUrl("//evil.example/x"), "");
assert.strictEqual(safeUrl("javascript:alert(1)"), "");
assert.strictEqual(safeUrl("data:text/html,<script>1</script>"), "");
assert.strictEqual(safeUrl("https://www.douyin.com/video/1"), "https://www.douyin.com/video/1");

// 2. postCard sets data-force properly and skips empty post_url link
const noUrlWithTranscript = postCard({
  id: 42,
  platform: "dy",
  creator_name: "博主",
  media_type: "video",
  title: "测试视频",
  post_url: "",
  transcript: "已有转写",
}, 0);
assert.ok(!noUrlWithTranscript.includes(">原文<"), "empty post_url should not render 原文 link");
assert.ok(noUrlWithTranscript.includes('data-action="transcribe" data-id="42" data-force="true"'));

const noTranscript = postCard({
  id: 43,
  platform: "dy",
  creator_name: "博主",
  media_type: "video",
  title: "未转写视频",
  post_url: "https://www.douyin.com/video/43",
  transcript: "",
}, 1);
assert.ok(noTranscript.includes('href="https://www.douyin.com/video/43"'));
assert.ok(noTranscript.includes('data-action="transcribe" data-id="43" data-force="false"'));

(async () => {
  const fetchCalls = [];
  fetchImpl = async (url, opts) => {
    fetchCalls.push({ url, body: opts?.body ? JSON.parse(opts.body) : null });
    if (url === "/api/posts/42/transcribe") {
      return { ok: true, json: async () => ({ job_id: "job-42", status: "running", progress: {} }) };
    }
    if (url === "/api/jobs") {
      return {
        ok: true,
        json: async () => ({
          jobs: [{ job_id: "job-42", kind: "transcribe_post", title: "t", status: "running", progress: {}, logs: [] }],
          wechat_watcher: { running: false },
          scheduler: { running: false },
        }),
      };
    }
    return { ok: true, json: async () => ({}) };
  };

  await doTranscribe(42, true, null);
  const trCall = fetchCalls.find((c) => c.url === "/api/posts/42/transcribe");
  assert.deepStrictEqual(trCall.body, { force: true, background: true });

  // 3. scheduleJobPolling survives transient failures with backoff and resets on recovery
  scheduledTimers.length = 0;
  state.pollTimer = null;
  state.pollFailures = 0;
  fetchImpl = async () => { throw new Error("network blip"); };

  scheduleJobPolling();
  assert.strictEqual(scheduledTimers.length, 1);
  assert.strictEqual(scheduledTimers[0].delay, 2500);
  await scheduledTimers[0].fn();

  assert.strictEqual(state.pollFailures, 1);
  assert.strictEqual(scheduledTimers.length, 2, "must reschedule after poll failure while job is active");
  assert.strictEqual(scheduledTimers[1].delay, 5000);

  // Recover on next poll
  fetchImpl = async () => ({
    ok: true,
    json: async () => ({
      jobs: [{ job_id: "job-42", kind: "transcribe_post", title: "t", status: "running", progress: {}, logs: [] }],
      wechat_watcher: { running: false },
      scheduler: { running: false },
    }),
  });
  await scheduledTimers[1].fn();
  assert.strictEqual(state.pollFailures, 0, "pollFailures must reset after successful poll");
  assert.strictEqual(scheduledTimers.length, 3);
  assert.strictEqual(scheduledTimers[2].delay, 2500);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", harness, str(app_js_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
