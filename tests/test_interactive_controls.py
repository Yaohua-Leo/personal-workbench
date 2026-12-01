"""Tests for .env persistence, WeChat history pulling, window digesting, and interactive APIs."""

from __future__ import annotations

import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace

from fastapi.testclient import TestClient

from workbench.config import Settings, update_env_file
from workbench.db import WorkbenchDB
from workbench.runtime import WorkbenchRuntime
from workbench.wechat_digest import run_hourly_digest
from workbench.wechat_watcher import parse_wechat_time_label, pull_chat_messages
from workbench.web import TOKEN_HEADER, create_app


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=tmp_path,
        workbench_db_path=tmp_path / "data" / "workbench.db",
        wechat_digest_dir=tmp_path / "output" / "wechat_digests",
        creator_report_dir=tmp_path / "output" / "creator_reports",
        audio_cache_dir=tmp_path / "data" / "audio_cache",
        llm_base_url="https://api.example.com/v1",
        llm_api_key="keep-secret-key",
        llm_model="test-model",
        wechat_listen_chats="R!co.",
        wechat_my_names="Leo",
    )


def test_update_env_file_preserves_comments_and_other_secrets(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# 配置文件\nLLM_API_KEY=keep-me\nWECHAT_LISTEN_CHATS=旧群\n",
        encoding="utf-8",
    )
    update_env_file(
        env_path,
        {
            "WECHAT_LISTEN_CHATS": "R!co., 新测试群",
            "WECHAT_MY_NAMES": "Leo, 小号",
        },
    )
    text = env_path.read_text(encoding="utf-8")
    assert "# 配置文件" in text
    assert "LLM_API_KEY=keep-me" in text
    assert "WECHAT_LISTEN_CHATS=R!co., 新测试群" in text
    assert "WECHAT_MY_NAMES=Leo, 小号" in text


def test_parse_wechat_time_label_formats() -> None:
    tz = timezone(timedelta(hours=8))
    ref = datetime(2026, 12, 1, 15, 30, 0, tzinfo=tz)

    assert parse_wechat_time_label("09:05", reference=ref) == "2026-12-01T09:05:00+08:00"
    assert parse_wechat_time_label("昨天 21:30", reference=ref) == "2026-11-30T21:30:00+08:00"
    assert parse_wechat_time_label("前天 08:00", reference=ref) == "2026-11-29T08:00:00+08:00"
    assert parse_wechat_time_label("11月28日 14:20", reference=ref) == "2026-11-28T14:20:00+08:00"
    assert parse_wechat_time_label("2026年11月20日 10:10", reference=ref) == "2026-11-20T10:10:00+08:00"


def test_pull_chat_messages_loads_more_cache_and_deduplicates(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, object]] = []

    class FakeWxWithNative:
        def __init__(self, **kwargs):
            self.core = SimpleNamespace(load_more_message=lambda *a, **kw: None)

        def GetSubWindow(self, name: str):
            return None

        def ChatWith(self, who: str, exact: bool = False):
            calls.append(("ChatWith", (who, exact)))

        def LoadMoreCache(self, load_times: int = 1):
            calls.append(("LoadMoreCache", load_times))

        def GetAllMessage(self):
            return [
                SimpleNamespace(attr="time", content="昨天 21:30"),
                SimpleNamespace(attr="friend", type="text", content="历史消息A", sender="Alice", id="hist-1"),
                SimpleNamespace(attr="self", type="text", content="收到历史消息", sender="", id="hist-2"),
            ]

    fake_mod = ModuleType("wxauto4")
    fake_mod.WeChat = FakeWxWithNative  # type: ignore[attr-defined]
    fake_mod.WxParam = SimpleNamespace(TELEMETRY_ENABLED=True, ENABLE_FILE_LOGGER=True, DEFAULT_SAVE_PATH="")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "wxauto4", fake_mod)

    db = WorkbenchDB(tmp_path / "workbench.db")
    res1 = pull_chat_messages(db, ["R!co."], download_dir=tmp_path / "dl", load_times=2, exact=True)
    assert ("ChatWith", ("R!co.", True)) in calls
    assert ("LoadMoreCache", 2) not in calls
    assert ("LoadMoreCache", 1) in calls
    assert res1["total_seen"] == 2
    assert res1["total_inserted"] == 2

    # Second pull should deduplicate cleanly
    res2 = pull_chat_messages(db, ["R!co."], download_dir=tmp_path / "dl", load_times=2, exact=True)
    assert res2["total_inserted"] == 0

    rows = db.get_pending_wechat_messages()
    assert len(rows) == 2
    assert "21:30:00" in rows[0]["received_at"]


def test_pull_chat_messages_falls_back_to_wheel_up_without_load_more_message(tmp_path: Path, monkeypatch) -> None:
    wheel_calls: list[int] = []

    class FakeParentCtrl:
        def WheelUp(self, **kwargs):
            wheel_calls.append(kwargs.get("wheelTimes", 0))

    class FakeMsgCtrl:
        def GetParentControl(self):
            return FakeParentCtrl()

    class FakeWxFree4:
        def __init__(self, **kwargs):
            self.core = SimpleNamespace()  # no load_more_message attribute in free wxauto4
            self.step = 0

        def GetSubWindow(self, name: str):
            return None

        def ChatWith(self, who: str, exact: bool = False):
            pass

        def LoadMoreCache(self, load_times: int = 1):
            raise AttributeError("'WeChatMainWnd' object has no attribute 'load_more_message'")

        def GetAllMessage(self):
            idx = len(wheel_calls)
            if idx == 0:
                return [
                    SimpleNamespace(attr="time", content="10:00", control=FakeMsgCtrl()),
                    SimpleNamespace(attr="friend", type="text", content="最新消息", sender="Alice", control=FakeMsgCtrl()),
                ]
            return [
                SimpleNamespace(attr="time", content="09:30", control=FakeMsgCtrl()),
                SimpleNamespace(attr="friend", type="text", content="更早一条消息", sender="Alice", control=FakeMsgCtrl()),
                SimpleNamespace(attr="time", content="10:00", control=FakeMsgCtrl()),
                SimpleNamespace(attr="friend", type="text", content="最新消息", sender="Alice", control=FakeMsgCtrl()),
            ]

    fake_mod = ModuleType("wxauto4")
    fake_mod.WeChat = FakeWxFree4  # type: ignore[attr-defined]
    fake_mod.WxParam = SimpleNamespace(TELEMETRY_ENABLED=True, ENABLE_FILE_LOGGER=True, DEFAULT_SAVE_PATH="")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "wxauto4", fake_mod)

    db = WorkbenchDB(tmp_path / "workbench_free.db")
    res = pull_chat_messages(db, ["R!co."], download_dir=tmp_path / "dl", load_times=1)
    assert len(wheel_calls) == 1
    assert res["total_seen"] == 2
    assert res["total_inserted"] == 2


def test_digest_supports_chat_filter_and_reunpack_summarized(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()

    db.insert_wechat_message(
        chat_name="R!co.",
        sender="Alice",
        content="@Leo 昨天下午要改接口",
        msg_uid="old-1",
        received_at="2026-11-30T16:00:00+08:00",
    )
    db.insert_wechat_message(
        chat_name="闲聊群",
        sender="Bob",
        content="今天吃火锅",
        msg_uid="old-2",
        received_at="2026-11-30T17:00:00+08:00",
    )

    class MockSummarizer:
        def summarize(self, grouped_prompt: str):
            return {
                "high_priority": [],
                "summaries": [{"chat_name": "R!co.", "message_count": 1, "summary": "改接口"}],
            }

    first = run_hourly_digest(
        db,
        settings,
        summarizer=MockSummarizer(),
        chat_names=["R!co."],
        notify=False,
    )
    assert first.kept_count == 1

    # Re-unpack same historical message with include_summarized=True + time range
    re_dry = run_hourly_digest(
        db,
        settings,
        since_iso="2026-11-30T00:00",
        until_iso="2026-12-01T00:00",
        chat_names=["R!co."],
        include_summarized=True,
        dry_run=True,
        notify=False,
    )
    assert re_dry.total_pending == 1
    assert "昨天下午要改接口" in re_dry.grouped_text


def test_interactive_api_controls_and_runtime(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    (tmp_path / ".env").write_text("LLM_API_KEY=keep-secret-key\n", encoding="utf-8")
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    rt = WorkbenchRuntime(settings, db)

    monkeypatch.setattr(rt, "check_wechat", lambda: {"process_running": True, "wxauto_connected": True, "nickname": "Leo", "session_count": 5, "detected_versions": ["4.2.0.13"], "visible_windows": [], "desktop_name": "Default", "error": ""})
    monkeypatch.setattr(rt, "list_wechat_sessions", lambda: [{"name": "R!co.", "time": "03:00", "content": "hi"}])
    monkeypatch.setattr(rt, "pull_wechat_history", lambda **kwargs: {"chats": ["R!co."], "load_times": 3, "total_seen": 1, "total_inserted": 1, "per_chat": {"R!co.": {"seen": 1, "inserted": 1}}})
    monkeypatch.setattr(rt, "start_crawl_job", lambda **kwargs: {"job_id": "job123", "kind": "crawl", "title": kwargs["target"], "status": "running", "logs": []})

    app = create_app(settings, runtime=rt)
    with TestClient(app, base_url="http://127.0.0.1:8765", headers={TOKEN_HEADER: app.state.api_token}) as client:
        put_res = client.put(
            "/api/settings/wechat",
            json={"listen_chats": "R!co., 研发群", "my_names": "Leo, 老板"},
        )
        assert put_res.status_code == 200
        assert put_res.json()["listen_chats"] == ["R!co.", "研发群"]
        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "LLM_API_KEY=keep-secret-key" in env_text
        assert "WECHAT_LISTEN_CHATS=R!co.,研发群" in env_text

        assert client.post("/api/wechat/check").json()["wxauto_connected"] is True
        assert client.get("/api/wechat/sessions").json()["sessions"][0]["name"] == "R!co."
        assert client.post("/api/wechat/pull", json={"chats": ["R!co."], "load_times": 3}).json()["total_inserted"] == 1

        sched_on = client.post("/api/scheduler/start", json={"digest_minute": 0, "sync_minutes": 15}).json()
        assert sched_on["running"] is True
        assert len(sched_on["jobs"]) == 2
        sched_off = client.post("/api/scheduler/stop").json()
        assert sched_off["running"] is False

        crawl_res = client.post(
            "/api/crawl",
            json={
                "platform": "dy",
                "crawler_type": "creator",
                "target": "https://www.douyin.com/user/MS4wLjABAAAAB92s1iYJ6Kr4B6RpP3zenR2DywmkuBBX-RKYLExuNHk?from_tab_name=main",
                "max_notes": 10,
            },
        )
        assert crawl_res.status_code == 200
        assert crawl_res.json()["job_id"] == "job123"

        db.insert_wechat_message(chat_name="R!co.", sender="A", content="历史消息", msg_uid="x1")
        msgs = client.get("/api/wechat/messages?chat_name=R!co.&include_summarized=true").json()
        assert len(msgs["messages"]) == 1
        assert "R!co." in msgs["chat_names"]


def test_llm_settings_masking_persistence_and_vendor_assets(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    (tmp_path / ".env").write_text(
        "LLM_BASE_URL=https://api.example.com/v1\nLLM_API_KEY=sk-1234567890abcdef\nLLM_MODEL=test-model\nWECHAT_LISTEN_CHATS=R!co.\n",
        encoding="utf-8",
    )
    settings.llm_api_key = "sk-1234567890abcdef"
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    rt = WorkbenchRuntime(settings, db)

    fake_openai_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="OK"))]
                )
            )
        )
    )
    probe = rt.test_llm_connection(client=fake_openai_client)
    assert probe["ok"] is True
    assert probe["reply"] == "OK"

    app = create_app(settings, runtime=rt)
    with TestClient(app, base_url="http://127.0.0.1:8765", headers={TOKEN_HEADER: app.state.api_token}) as client:
        # Plaintext key must never be exposed in GET endpoints
        status = client.get("/api/status").json()
        assert "sk-1234567890abcdef" not in str(status)
        assert status["llm_api_key_masked"] == "sk-1...cdef"

        llm_cfg = client.get("/api/settings/llm").json()
        assert llm_cfg["api_key_configured"] is True
        assert llm_cfg["api_key_masked"] == "sk-1...cdef"

        # Empty api_key keeps the existing secret intact
        upd1 = client.put(
            "/api/settings/llm",
            json={"base_url": "https://api.deepseek.com/", "model": "deepseek-chat", "api_key": ""},
        )
        assert upd1.status_code == 200
        assert upd1.json()["base_url"] == "https://api.deepseek.com"
        assert upd1.json()["model"] == "deepseek-chat"
        assert upd1.json()["api_key_masked"] == "sk-1...cdef"
        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "LLM_API_KEY=sk-1234567890abcdef" in env_text
        assert "WECHAT_LISTEN_CHATS=R!co." in env_text

        # Non-empty api_key updates the secret cleanly
        upd2 = client.put(
            "/api/settings/llm",
            json={"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini", "api_key": "sk-newkey9988"},
        )
        assert upd2.status_code == 200
        assert upd2.json()["api_key_masked"] == "sk-n...9988"
        assert "LLM_API_KEY=sk-newkey9988" in (tmp_path / ".env").read_text(encoding="utf-8")

        # Invalid URL returns HTTP 400
        bad = client.put("/api/settings/llm", json={"base_url": "not-a-url", "model": "m", "api_key": ""})
        assert bad.status_code == 400

        # All vendored open-source UI & animation bundles must load cleanly
        for asset in (
            "/static/vendor/lucide.min.js",
            "/static/vendor/anime.umd.min.js",
            "/static/vendor/marked.min.js",
            "/static/vendor/purify.min.js",
            "/static/vendor/chart.umd.min.js",
            "/static/vendor/auto-animate.min.js",
        ):
            r = client.get(asset)
            assert r.status_code == 200, asset
            assert len(r.content) > 1000, asset
