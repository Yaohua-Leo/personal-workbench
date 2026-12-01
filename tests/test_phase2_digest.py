"""Unit and integration tests for Phase 2 WeChat denoising, LLM digest, and scheduler."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError

from workbench.cli import main as cli_main
from workbench.config import Settings
from workbench.db import WorkbenchDB
from workbench.scheduler import build_scheduler, describe_scheduler_jobs
from workbench.wechat_digest import (
    OpenAICompatSummarizer,
    chunk_chat_blocks,
    filter_noise_messages,
    parse_digest_json,
    run_hourly_digest,
)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=tmp_path,
        workbench_db_path=tmp_path / "data" / "workbench.db",
        wechat_digest_dir=tmp_path / "output" / "wechat_digests",
        creator_report_dir=tmp_path / "output" / "creator_reports",
        llm_base_url="https://api.example.com/v1",
        llm_api_key="test-key",
        llm_model="test-model",
        wechat_my_names="Leo",
    )


def test_filter_noise_messages_preserves_mentions_links_and_files() -> None:
    msgs = [
        {"id": 1, "msg_type": "text", "content": "[微笑]"},
        {"id": 2, "msg_type": "text", "content": "收到！"},
        {"id": 3, "msg_type": "system", "content": "张三撤回了一条消息"},
        {"id": 4, "msg_type": "text", "content": "1"},
        {"id": 5, "msg_type": "text", "content": "@Leo 下午三点前发我合同"},
        {"id": 6, "msg_type": "text", "content": "收到 https://example.com/spec"},
        {"id": 7, "msg_type": "file", "content": "Q4计划.pdf"},
    ]
    kept, noise = filter_noise_messages(msgs, my_names=["Leo"])
    assert [m["id"] for m in noise] == [1, 2, 3, 4]
    assert [m["id"] for m in kept] == [5, 6, 7]


def test_parse_digest_json_tolerates_markdown_fences() -> None:
    fenced = """```json
    {
      "high_priority": [{"chat_name": "研发群", "action_item": "提交PR"}],
      "summaries": [{"chat_name": "研发群", "message_count": 3, "summary": "讨论发版"}]
    }
    ```"""
    parsed = parse_digest_json(fenced)
    assert parsed["high_priority"][0]["action_item"] == "提交PR"
    assert parsed["summaries"][0]["summary"] == "讨论发版"


def test_openai_compat_summarizer_retries_without_response_format() -> None:
    calls: list[dict] = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if "response_format" in kwargs:
                req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
                resp = httpx.Response(400, request=req)
                raise BadRequestError(
                    "response_format is not supported",
                    response=resp,
                    body={"error": {"message": "response_format is not supported"}},
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"high_priority": [], "summaries": [{"chat_name": "群A", "summary": "ok"}]}'
                        )
                    )
                ]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    summarizer = OpenAICompatSummarizer(
        api_key="k",
        base_url="https://api.example.com/v1",
        model="m",
        client=fake_client,  # type: ignore[arg-type]
    )
    out = summarizer.summarize("### 会话: 群A\n[10:00] 张三: 准备上线")
    assert len(calls) == 2
    assert "response_format" in calls[0]
    assert "response_format" not in calls[1]
    assert out["summaries"][0]["chat_name"] == "群A"


def test_run_hourly_digest_dry_run_and_commit_flow(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()

    db.insert_wechat_message(
        chat_name="R!co.",
        sender="Alice",
        content="[捂脸]",
        msg_uid="m1",
        received_at="2026-12-01T09:10:00+08:00",
    )
    db.insert_wechat_message(
        chat_name="R!co.",
        sender="Bob",
        content="@Leo 今晚6点前把接口文档发群里",
        msg_uid="m2",
        received_at="2026-12-01T09:15:00+08:00",
    )

    dry = run_hourly_digest(db, settings, dry_run=True, notify=False)
    assert dry.dry_run is True
    assert dry.total_pending == 2
    assert dry.noise_count == 1
    assert dry.kept_count == 1
    assert "@提醒" in dry.grouped_text
    assert db.get_stats()["wechat_messages_pending"] == 2

    class MockSummarizer:
        def summarize(self, grouped_prompt: str):
            assert "接口文档" in grouped_prompt
            return {
                "high_priority": [
                    {
                        "chat_name": "R!co.",
                        "sender": "Bob",
                        "reason": "@我 + 明确截止时间",
                        "action_item": "发送接口文档到群里",
                        "deadline": "今晚6点前",
                        "time": "09:15",
                    }
                ],
                "summaries": [
                    {
                        "chat_name": "R!co.",
                        "message_count": 1,
                        "summary": "Bob 提醒 Leo 在今晚6点前发送接口文档。",
                        "key_links_or_files": [],
                    }
                ],
            }

    res = run_hourly_digest(
        db,
        settings,
        summarizer=MockSummarizer(),
        until_iso="2026-12-01T10:00:00+08:00",
        notify=False,
    )
    assert res.digest_id is not None
    assert res.kept_count == 1
    assert res.noise_count == 1
    assert Path(res.markdown_path).exists()
    assert "发送接口文档到群里" in Path(res.markdown_path).read_text(encoding="utf-8")

    stats = db.get_stats()
    assert stats["wechat_messages_pending"] == 0
    assert stats["wechat_hourly_digests"] == 1
    recent = db.list_recent_digests()
    assert len(recent) == 1
    assert recent[0]["high_priority"][0]["deadline"] == "今晚6点前"


def test_run_hourly_digest_preserves_pending_on_llm_failure(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    db.insert_wechat_message(
        chat_name="R!co.",
        sender="Bob",
        content="重要讨论内容，不能丢失",
        msg_uid="m-fail",
        received_at="2026-12-01T09:15:00+08:00",
    )

    class FailingSummarizer:
        def summarize(self, grouped_prompt: str):
            raise RuntimeError("API timeout")

    with pytest.raises(RuntimeError, match="API timeout"):
        run_hourly_digest(db, settings, summarizer=FailingSummarizer(), notify=False)

    assert db.get_stats()["wechat_messages_pending"] == 1
    assert db.get_stats()["wechat_hourly_digests"] == 0


def test_chunk_chat_blocks_and_scheduler_registration(tmp_path: Path) -> None:
    chunks = chunk_chat_blocks([("A", "x" * 100), ("B", "y" * 100)], max_chars_per_chunk=120)
    assert len(chunks) == 2

    settings = _make_settings(tmp_path)
    sched = build_scheduler(settings, digest_minute=5, sync_minutes=10, background=True)
    jobs = describe_scheduler_jobs(sched)
    assert {j["id"] for j in jobs} == {"hourly_wechat_digest", "mediacrawler_sync"}


def test_cli_digest_dry_run_and_digests_empty(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WORKBENCH_DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("WECHAT_DIGEST_DIR", str(tmp_path / "digests"))
    monkeypatch.setenv("CREATOR_REPORT_DIR", str(tmp_path / "reports"))

    assert cli_main(["digest", "--dry-run"]) == 0
    assert cli_main(["digests"]) == 0
