"""Unit and integration tests for Phase 1 workbench components."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

from workbench.cli import main as cli_main
from workbench.db import WorkbenchDB
from workbench.media_sync import format_timestamp, parse_metric_count, sync_from_mediacrawler_sqlite
from workbench.wechat_watcher import extract_message_payload


def test_db_schema_wal_and_idempotent_wechat_insert(tmp_path: Path) -> None:
    db = WorkbenchDB(tmp_path / "workbench.db")
    db.init_schema()

    with db.connect() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"

    inserted_1 = db.insert_wechat_message(
        chat_name="产品研发群",
        chat_type="group",
        sender="张三",
        content="今天下午三点前提交版本周报 @Leo",
        msg_uid="uid-001",
        received_at="2026-12-01T10:15:00+08:00",
    )
    inserted_2 = db.insert_wechat_message(
        chat_name="产品研发群",
        chat_type="group",
        sender="张三",
        content="今天下午三点前提交版本周报 @Leo",
        msg_uid="uid-001",
        received_at="2026-12-01T10:15:00+08:00",
    )
    assert inserted_1 is True
    assert inserted_2 is False

    pending = db.get_pending_wechat_messages()
    assert len(pending) == 1
    assert pending[0]["chat_name"] == "产品研发群"

    # >= 3 chars uses FTS5 trigram index
    hits_long = db.search_wechat_messages("交版本")
    assert len(hits_long) == 1
    assert hits_long[0]["msg_uid"] == "uid-001"

    # < 3 chars uses LIKE fallback accurately for Chinese 2-char keywords
    hits_short = db.search_wechat_messages("周报")
    assert len(hits_short) == 1
    assert hits_short[0]["msg_uid"] == "uid-001"


def test_extract_message_payload_handles_types_and_skips_noise() -> None:
    assert extract_message_payload(SimpleNamespace(attr="time", content="10:30"), "测试群") is None
    assert extract_message_payload(SimpleNamespace(attr="friend", content="   "), "测试群") is None

    self_msg = extract_message_payload(
        SimpleNamespace(
            attr="self",
            type="text",
            content="收到，马上处理",
            sender="",
            id="native-99",
            chat_info={"chat_name": "测试群", "chat_type": "group"},
        ),
        fallback_chat_name="fallback",
    )
    assert self_msg is not None
    assert self_msg["sender"] == "Self"
    assert self_msg["chat_name"] == "测试群"
    assert self_msg["chat_type"] == "group"

    sys_msg = extract_message_payload(
        SimpleNamespace(attr="system", type="other", content="张三撤回了一条消息", sender=""),
        fallback_chat_name="测试群",
    )
    assert sys_msg is not None
    assert sys_msg["msg_type"] == "system"
    assert sys_msg["sender"] == "System"


def test_parse_metric_count_and_timestamp() -> None:
    assert parse_metric_count("1.2万") == 12000
    assert parse_metric_count("3.5k") == 3500
    assert parse_metric_count("42+") == 42
    assert parse_metric_count(None) == 0
    assert parse_metric_count("") == 0

    iso_sec = format_timestamp(1733011200)
    assert iso_sec.startswith("2024-")
    iso_ms = format_timestamp("1733011200000")
    assert iso_ms == iso_sec


def test_sync_from_mediacrawler_sqlite(tmp_path: Path) -> None:
    mc_db_path = tmp_path / "sqlite_tables.db"
    mc_conn = sqlite3.connect(mc_db_path)
    mc_conn.executescript(
        """
        CREATE TABLE xhs_note (
            id INTEGER PRIMARY KEY,
            creator_hash TEXT,
            nickname TEXT,
            note_id TEXT,
            type TEXT,
            title TEXT,
            desc TEXT,
            time INTEGER,
            liked_count TEXT,
            collected_count TEXT,
            comment_count TEXT,
            share_count TEXT,
            note_url TEXT
        );
        CREATE TABLE xhs_note_comment (
            id INTEGER PRIMARY KEY,
            comment_id TEXT,
            note_id TEXT,
            nickname TEXT,
            content TEXT,
            like_count TEXT,
            create_time INTEGER
        );
        INSERT INTO xhs_note (
            creator_hash, nickname, note_id, type, title, desc, time,
            liked_count, collected_count, comment_count, share_count, note_url
        ) VALUES (
            'hash_abc', 'AI效率君', 'note_101', 'normal', '本地AI工作台实战',
            '用SQLite和Python搭建自己的信息工作流', 1733011200000,
            '1.5万', '2300', '180', '95', 'https://www.xiaohongshu.com/explore/note_101'
        );
        INSERT INTO xhs_note_comment (
            comment_id, note_id, nickname, content, like_count, create_time
        ) VALUES
            ('c1', 'note_101', '路人甲', '普通评论', '5', 1733011300),
            ('c2', 'note_101', '高赞网友', '求开源仓库地址！', '320', 1733011400);
        """
    )
    mc_conn.commit()
    mc_conn.close()

    wb_db = WorkbenchDB(tmp_path / "workbench.db")
    summary = sync_from_mediacrawler_sqlite(wb_db, mc_db_path)
    assert summary["creators_synced"] == 1
    assert summary["posts_synced"] == 1
    assert summary["per_platform"]["xhs"] == 1

    # Re-sync must remain idempotent
    summary_again = sync_from_mediacrawler_sqlite(wb_db, mc_db_path)
    assert summary_again["posts_synced"] == 1
    assert wb_db.get_stats()["creator_posts"] == 1

    posts = wb_db.search_creator_posts("信息工作流")
    assert len(posts) == 1
    assert posts[0]["likes_count"] == 15000
    assert posts[0]["collects_count"] == 2300
    assert '"高赞网友"' in posts[0]["top_comments_json"]
    assert posts[0]["top_comments_json"].index("高赞网友") < posts[0]["top_comments_json"].index("路人甲")


def test_cli_init_and_status(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "cli_workbench.db"
    monkeypatch.setenv("WORKBENCH_DB_PATH", str(db_path))
    monkeypatch.setenv("WECHAT_DIGEST_DIR", str(tmp_path / "digests"))
    monkeypatch.setenv("CREATOR_REPORT_DIR", str(tmp_path / "reports"))

    assert cli_main(["init-db"]) == 0
    assert db_path.exists()
    assert cli_main(["status"]) == 0


def test_diagnose_wechat_reports_sandbox_desktop(tmp_path: Path, monkeypatch) -> None:
    import workbench.wechat_watcher as ww

    monkeypatch.setattr(ww, "_inspect_weixin_processes", lambda: (True, ["4.2.0.13"]))
    monkeypatch.setattr(ww, "_list_weixin_windows", lambda: [])
    monkeypatch.setattr(ww, "_current_desktop_name", lambda: "exebox-TEST")
    # Never touch the real WeChat client: replace wxauto4 with a fake whose WeChat() cannot connect.
    import sys
    import types

    fake = types.ModuleType("wxauto4")

    class _FakeWeChat:
        def __init__(self, *args, **kwargs) -> None:
            raise RuntimeError("fake wxauto4: no WeChat window")

    class _FakeWxParam:
        pass

    fake.WeChat = _FakeWeChat  # type: ignore[attr-defined]
    fake.WxParam = _FakeWxParam  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "wxauto4", fake)
    monkeypatch.setattr(ww, "_configure_wxauto_params", lambda _d: None)

    diag = ww.diagnose_wechat(tmp_path / "dl")
    assert diag.wxauto_connected is False
    assert diag.desktop_name == "exebox-TEST"
    assert "隔离桌面" in diag.error
