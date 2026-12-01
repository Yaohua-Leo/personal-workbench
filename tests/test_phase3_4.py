"""Unit and API integration tests for Phase 3 (RSS, ASR, Map/Reduce) and Phase 4 (Dashboard)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from workbench.config import Settings
from workbench.creator_analyzer import analyze_post, build_creator_profile
from workbench.db import WorkbenchDB
from workbench.rss_ingest import parse_feed_entries, register_rss_creator, sync_all_rss_creators
from workbench.video_asr import parse_subtitle_text, transcribe_post
from workbench.web import TOKEN_HEADER, create_app


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=tmp_path,
        workbench_db_path=tmp_path / "data" / "workbench.db",
        wechat_digest_dir=tmp_path / "output" / "wechat_digests",
        creator_report_dir=tmp_path / "output" / "creator_reports",
        audio_cache_dir=tmp_path / "data" / "audio_cache",
        llm_base_url="https://api.example.com/v1",
        llm_api_key="test-key",
        llm_model="test-model",
        wechat_my_names="Leo",
    )


def test_parse_rss_and_json_feeds_and_sync(tmp_path: Path) -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8" ?>
    <rss version="2.0"><channel>
      <title>B站UP主动态</title>
      <item>
        <guid>bv_100</guid>
        <title>手搓本地AI工作台</title>
        <link>https://www.bilibili.com/video/BV1xx411c7mD</link>
        <description><![CDATA[<p>今天分享一套完整工作流</p><p>第二段详情</p>]]></description>
        <pubDate>Tue, 01 Dec 2026 02:00:00 +0800</pubDate>
      </item>
    </channel></rss>"""

    title_rss, items_rss = parse_feed_entries(rss_xml)
    assert title_rss == "B站UP主动态"
    assert len(items_rss) == 1
    assert items_rss[0]["media_type"] == "video"
    assert "完整工作流\n第二段详情" in items_rss[0]["content"]

    json_feed = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "科技早报公众号",
            "items": [
                {
                    "id": "mp_001",
                    "url": "https://mp.weixin.qq.com/s/abc",
                    "title": "AI 行业早报",
                    "content_html": "<p>重点关注开源本地模型进展</p>",
                    "date_published": "2026-12-01T08:00:00+08:00",
                }
            ],
        },
        ensure_ascii=False,
    )
    title_json, items_json = parse_feed_entries(json_feed)
    assert title_json == "科技早报公众号"
    assert len(items_json) == 1
    assert items_json[0]["media_type"] == "article"

    db = WorkbenchDB(tmp_path / "workbench.db")
    db.init_schema()
    register_rss_creator(db, name="UP主A", feed_url="http://127.0.0.1:1200/bilibili/user/video/1", fetch_mode="rsshub")
    register_rss_creator(db, name="公众号B", feed_url="http://127.0.0.1:4000/feeds/mp_b.json", fetch_mode="wewe_rss")

    def handler(request: httpx.Request) -> httpx.Response:
        if "bilibili" in str(request.url):
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(200, text=json_feed)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = sync_all_rss_creators(db, http_client=client)
    assert summary["creators_synced"] == 2
    assert summary["posts_synced"] == 2
    assert summary["errors"] == []
    assert db.get_stats()["creator_posts"] == 2


def test_parse_subtitle_text_and_transcribe_post(tmp_path: Path, monkeypatch) -> None:
    raw_vtt = """WEBVTT
Kind: captions
Language: zh-Hans

00:00:00.000 --> 00:00:02.000
<c>大家好</c>欢迎来到本期视频

00:00:02.000 --> 00:00:04.000
大家好欢迎来到本期视频

00:00:04.000 --> 00:00:07.000
今天讲本地 SQLite 架构
"""
    parsed = parse_subtitle_text(raw_vtt)
    assert parsed == "大家好欢迎来到本期视频\n今天讲本地 SQLite 架构"

    settings = _make_settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    cid = db.upsert_creator(platform="bili", creator_uid="up1", name="技术UP")
    pid = db.upsert_creator_post(
        creator_id=cid,
        platform="bili",
        post_uid="BV1test",
        title="架构教程",
        post_url="https://www.bilibili.com/video/BV1test",
        media_type="video",
    )

    monkeypatch.setattr(
        "workbench.video_asr.transcribe_video_url",
        lambda url, **kwargs: ("这是从CUDA提取的口播逐字稿内容", "faster-whisper"),
    )
    res = transcribe_post(db, settings, pid)
    assert res["source"] == "faster-whisper"
    assert res["chars"] > 0

    hits = db.search_creator_posts("口播逐字稿")
    assert len(hits) == 1
    assert hits[0]["id"] == pid


def test_creator_map_and_reduce_pipeline(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    cid = db.upsert_creator(platform="dy", creator_uid="dy_1", name="效率博主")
    p1 = db.upsert_creator_post(
        creator_id=cid,
        platform="dy",
        post_uid="post_1",
        title="为什么你的AI工作流总是半途而废？",
        content="先通数据，再接AI，最后做界面。",
        transcript="详细解释四阶段MVP落地法",
        likes_count=5200,
        comments_count=310,
        top_comments=[{"author": "粉丝", "content": "求代码仓库！", "likes_count": 88}],
    )
    p2 = db.upsert_creator_post(
        creator_id=cid,
        platform="dy",
        post_uid="post_2",
        title="日常随手拍",
        content="今天吃了个便当",
        likes_count=45,
        comments_count=2,
    )

    class FakeAnalyzerLLM:
        model = "fake-model"

        def complete_json(self, *, system_prompt: str, user_prompt: str, temperature: float = 0.2):
            if "单篇" in system_prompt:
                return {
                    "title_hook": "反问痛点型开头",
                    "core_thesis": "工作台必须先打通本地数据管道。",
                    "narrative_structure": "痛点引入 -> 架构图 -> 落地步骤",
                    "emotional_value": "解决焦虑与实操获得感",
                    "comment_pain_points": ["求开源代码", "问微信4.x兼容问题"],
                }
            assert "效率博主" in user_prompt
            return {
                "topic_distribution": {"AI工程实战": 1, "生活日常": 1},
                "posting_cadence": "高频穿插干货与日常",
                "hit_vs_flop_insights": "带反问痛点与具体方法论的作品互动显著高于泛泛日常。",
                "actionable_takeaways": ["保持痛点+实操结构", "补足视频字幕和源码链接"],
            }

    llm = FakeAnalyzerLLM()
    map_res = analyze_post(db, settings, p1, llm=llm)
    assert map_res["cached"] is False
    assert Path(map_res["markdown_path"]).exists()

    # Second call uses cache unless force=True
    cached_res = analyze_post(db, settings, p1, llm=llm)
    assert cached_res["cached"] is True

    reduce_res = build_creator_profile(db, settings, cid, window_size=20, llm=llm, analyze_missing=True)
    assert reduce_res["window_post_count"] == 2
    assert Path(reduce_res["markdown_path"]).exists()
    # Both posts should now have Map analyses
    assert db.get_stats()["post_analyses"] == 2
    assert db.get_stats()["creator_profiles"] == 1
    assert db.get_creator_post(p2)["analysis_id"] is not None


def test_fastapi_dashboard_end_to_end(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = WorkbenchDB(settings.db_file)
    db.init_schema()
    db.insert_wechat_message(
        chat_name="R!co.",
        sender="Alice",
        content="@Leo 记得下午三点评审工作台需求",
        msg_uid="wc-1",
        received_at="2026-12-01T10:00:00+08:00",
    )

    class MockSummarizer:
        def summarize(self, grouped_prompt: str):
            return {
                "high_priority": [
                    {
                        "chat_name": "R!co.",
                        "sender": "Alice",
                        "reason": "@我 + 会议时间",
                        "action_item": "参加下午三点需求评审",
                        "deadline": "下午三点",
                        "time": "10:00",
                    }
                ],
                "summaries": [
                    {
                        "chat_name": "R!co.",
                        "message_count": 1,
                        "summary": "Alice 提醒 Leo 下午三点评审工作台需求。",
                        "key_links_or_files": [],
                    }
                ],
            }

    class MockAnalyzer:
        model = "mock-analyzer"

        def complete_json(self, *, system_prompt: str, user_prompt: str, temperature: float = 0.2):
            return {
                "title_hook": "教程Hook",
                "core_thesis": "核心观点",
                "narrative_structure": "三段式",
                "emotional_value": "干货感",
                "comment_pain_points": ["求链接"],
                "topic_distribution": {"技术": 1},
                "posting_cadence": "每周两更",
                "hit_vs_flop_insights": "实操类表现更好",
                "actionable_takeaways": ["继续深耕工程实操"],
            }

    app = create_app(settings, summarizer=MockSummarizer(), analyzer_llm=MockAnalyzer())
    client = TestClient(app, base_url="http://127.0.0.1:8765", headers={TOKEN_HEADER: app.state.api_token})

    assert client.get("/").status_code == 200
    assert "本地 AI 工作台" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200

    status = client.get("/api/status").json()
    assert status["stats"]["wechat_messages_pending"] == 1

    run_res = client.post("/api/digests/run", json={"dry_run": False, "notify": False})
    assert run_res.status_code == 200
    assert run_res.json()["high_priority"][0]["action_item"] == "参加下午三点需求评审"

    rss_res = client.post(
        "/api/creators/rss",
        json={"name": "科技博主", "feed_url": "http://127.0.0.1:1200/bili/1", "fetch_mode": "rsshub"},
    )
    assert rss_res.status_code == 200
    cid = rss_res.json()["creator_id"]

    pid = db.upsert_creator_post(
        creator_id=cid,
        platform="bili",
        post_uid="v1",
        title="工作台实操演示",
        content="双栏看板与自动化简报",
        likes_count=300,
    )

    assert client.post(f"/api/posts/{pid}/analyze", json={"force": False}).status_code == 200
    assert client.post(f"/api/creators/{cid}/profile", json={"window_size": 10}).status_code == 200

    posts_payload = client.get(f"/api/posts?creator_id={cid}").json()
    assert len(posts_payload["posts"]) == 1
    assert posts_payload["posts"][0]["title_hook"] == "教程Hook"
    assert len(posts_payload["profiles"]) == 1

    search_payload = client.get("/api/search?q=工作台").json()
    assert len(search_payload["wechat_messages"]) == 1
    assert len(search_payload["creator_posts"]) == 1
