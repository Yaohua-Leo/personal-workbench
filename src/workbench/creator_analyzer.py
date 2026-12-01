"""Map/Reduce AI analysis pipeline for individual creator posts and longitudinal creator profiles."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from workbench.config import Settings
from workbench.db import WorkbenchDB
from workbench.llm_client import OpenAICompatClient
from workbench.progress import CancelCheck, ProgressCallback, checkpoint, report

_MAP_SYSTEM_PROMPT = """你是一位资深新媒体内容策略分析师。请对给定博主单篇作品的正文、视频转写稿与高赞评论做深度结构化拆解。

严格输出合法 JSON 对象，格式如下：
{
  "title_hook": "标题与开头前3秒/前2行使用的钩子技巧（如痛点反问、反常识、数据冲击等）",
  "core_thesis": "核心论点或核心价值主张（2-4句话）",
  "narrative_structure": "叙事/内容结构拆解（按段落或节奏阶段列出）",
  "emotional_value": "调动的情绪价值或社交货币（如焦虑共鸣、爽感、干货收藏欲、认同感）",
  "comment_pain_points": ["评论区高频痛点、核心质疑或延伸需求（数组，3-6条）"]
}

要求：完全基于提供的内容与评论做提炼，不得捏造原文没有的信息。"""

_REDUCE_SYSTEM_PROMPT = """你是一位资深自媒体账号诊断专家。请根据同一位博主近期多篇作品的结构化拆解结果和真实互动数据，做纵向规律总结。

严格输出合法 JSON 对象，格式如下：
{
  "topic_distribution": {"选题方向A": 5, "选题方向B": 3},
  "posting_cadence": "发布频率、时间节奏与内容形态倾向总结",
  "hit_vs_flop_insights": "高互动爆款作品与低流量作品在标题Hook、选题切入、情绪张力和评论区反馈上的核心差异",
  "actionable_takeaways": ["可复用的创作/选题建议（3-5条）"]
}

要求：严格依据输入统计和作品摘要做对比归因，给出具体可落地的判断。"""


class JsonCompleterProtocol(Protocol):
    """Protocol for JSON-returning LLM clients (enables clean mocking in tests)."""

    model: str

    def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
    ) -> dict[str, Any]: ...


def _safe_filename(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (value or "").strip()).strip("_.")
    return (cleaned[:60] if cleaned else fallback)


def _format_comments_block(top_comments_json: str) -> str:
    try:
        comments = json.loads(top_comments_json or "[]")
    except json.JSONDecodeError:
        return "（无有效评论数据）"
    if not comments:
        return "（暂无评论数据）"
    lines = []
    for idx, c in enumerate(comments[:10], start=1):
        author = c.get("author") or "匿名"
        likes = c.get("likes_count", 0)
        text = str(c.get("content") or "").strip()
        lines.append(f"{idx}. [{author} | 👍{likes}] {text}")
    return "\n".join(lines)


def _render_post_analysis_markdown(
    post: dict[str, Any],
    parsed: dict[str, Any],
) -> str:
    pain_points = parsed.get("comment_pain_points") or []
    pain_md = "\n".join(f"- {item}" for item in pain_points) if pain_points else "- 暂无明显评论痛点"
    lines = [
        f"# 单篇拆解：{post.get('title') or post.get('post_uid')}",
        "",
        f"- 博主：{post.get('creator_name', '')} ({post.get('platform', '')})",
        f"- 发布时间：{post.get('published_at') or '未知'}",
        f"- 互动：赞 {post.get('likes_count', 0)} / 评 {post.get('comments_count', 0)} / 藏 {post.get('collects_count', 0)} / 转 {post.get('shares_count', 0)}",
        f"- 链接：{post.get('post_url') or '无'}",
        "",
        "## 标题与开头 Hook",
        str(parsed.get("title_hook") or ""),
        "",
        "## 核心论点",
        str(parsed.get("core_thesis") or ""),
        "",
        "## 叙事结构",
        str(parsed.get("narrative_structure") or ""),
        "",
        "## 情绪价值",
        str(parsed.get("emotional_value") or ""),
        "",
        "## 评论区高频痛点与质疑",
        pain_md,
    ]
    return "\n".join(lines).rstrip() + "\n"


def _render_creator_profile_markdown(
    creator: dict[str, Any],
    window_count: int,
    parsed: dict[str, Any],
) -> str:
    dist = parsed.get("topic_distribution") or {}
    dist_lines = "\n".join(f"- {k}: {v}" for k, v in dist.items()) if isinstance(dist, dict) and dist else "- 暂无"
    takeaways = parsed.get("actionable_takeaways") or []
    takeaway_lines = "\n".join(f"- {item}" for item in takeaways) if takeaways else "- 暂无"
    lines = [
        f"# 博主纵向画像：{creator.get('name', '')} ({creator.get('platform', '')})",
        "",
        f"- 分析样本量：最近 {window_count} 篇作品",
        f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        "## 选题分布",
        dist_lines,
        "",
        "## 更新节奏与内容倾向",
        str(parsed.get("posting_cadence") or ""),
        "",
        "## 爆款 vs 低流量作品差异特征",
        str(parsed.get("hit_vs_flop_insights") or ""),
        "",
        "## 可复用策略建议",
        takeaway_lines,
    ]
    return "\n".join(lines).rstrip() + "\n"


def _default_llm(settings: Settings) -> OpenAICompatClient:
    return OpenAICompatClient.from_settings(settings)


def analyze_post(
    db: WorkbenchDB,
    settings: Settings,
    post_id: int,
    *,
    llm: JsonCompleterProtocol | None = None,
    force: bool = False,
    should_cancel: CancelCheck | None = None,
) -> dict[str, Any]:
    """Run Map-stage AI analysis on a single creator post and archive Markdown."""
    db.init_schema()
    post = db.get_creator_post(post_id)
    if not post:
        raise ValueError(f"未找到作品 ID={post_id}")

    if post.get("analysis_id") and not force:
        return {
            "post_id": post_id,
            "analysis_id": post["analysis_id"],
            "cached": True,
            "title_hook": post.get("title_hook", ""),
            "core_thesis": post.get("core_thesis", ""),
        }

    client = llm or _default_llm(settings)
    content_text = str(post.get("content") or "").strip()
    transcript_text = str(post.get("transcript") or "").strip()
    comments_block = _format_comments_block(str(post.get("top_comments_json") or "[]"))

    user_prompt = "\n".join(
        [
            f"平台：{post.get('platform', '')}",
            f"博主：{post.get('creator_name', '')}",
            f"标题：{post.get('title') or '（无标题）'}",
            f"发布时间：{post.get('published_at') or '未知'}",
            f"互动数据：点赞 {post.get('likes_count', 0)}，评论 {post.get('comments_count', 0)}，收藏 {post.get('collects_count', 0)}，转发 {post.get('shares_count', 0)}",
            "",
            "【作品正文/简介】",
            content_text[:4000] if content_text else "（无正文）",
            "",
            "【视频字幕/语音转写稿】",
            transcript_text[:6000] if transcript_text else "（无转写稿）",
            "",
            "【高赞评论摘录】",
            comments_block,
        ]
    )

    checkpoint(should_cancel)
    parsed = client.complete_json(
        system_prompt=_MAP_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        temperature=0.2,
    )
    checkpoint(should_cancel)

    pain_points_raw = parsed.get("comment_pain_points") or []
    pain_points = [str(item).strip() for item in pain_points_raw if str(item).strip()]
    full_md = _render_post_analysis_markdown(post, parsed)

    analysis_id = db.save_post_analysis(
        post_id=post_id,
        title_hook=str(parsed.get("title_hook") or ""),
        core_thesis=str(parsed.get("core_thesis") or ""),
        narrative_structure=str(parsed.get("narrative_structure") or ""),
        emotional_value=str(parsed.get("emotional_value") or ""),
        comment_pain_points=pain_points,
        full_markdown=full_md,
        model_name=getattr(client, "model", settings.llm_model),
    )

    creator_dir = settings.report_dir / _safe_filename(str(post.get("creator_name") or "creator")) / "posts"
    creator_dir.mkdir(parents=True, exist_ok=True)
    md_path = creator_dir / f"{_safe_filename(str(post.get('post_uid') or post_id))}.md"
    md_path.write_text(full_md, encoding="utf-8")

    return {
        "post_id": post_id,
        "analysis_id": analysis_id,
        "cached": False,
        "markdown_path": str(md_path),
        "title_hook": str(parsed.get("title_hook") or ""),
        "core_thesis": str(parsed.get("core_thesis") or ""),
        "narrative_structure": str(parsed.get("narrative_structure") or ""),
        "emotional_value": str(parsed.get("emotional_value") or ""),
        "comment_pain_points": pain_points,
    }


def build_creator_profile(
    db: WorkbenchDB,
    settings: Settings,
    creator_id: int,
    *,
    window_size: int = 30,
    llm: JsonCompleterProtocol | None = None,
    analyze_missing: bool = True,
    on_progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
) -> dict[str, Any]:
    """Run Reduce-stage longitudinal profile synthesis across a creator's recent posts."""
    db.init_schema()
    creator = db.get_creator(creator_id)
    if not creator:
        raise ValueError(f"未找到博主 ID={creator_id}")

    client = llm or _default_llm(settings)
    if analyze_missing:
        pending = db.get_posts_pending_analysis(creator_id=creator_id, limit=window_size)
        total_steps = len(pending) + 1
        for index, item in enumerate(pending, start=1):
            checkpoint(should_cancel)
            report(on_progress, index - 1, total_steps, f"补齐单篇拆解 {index}/{len(pending)}：{str(item.get('title') or '')[:24]}")
            analyze_post(db, settings, int(item["id"]), llm=client, force=False, should_cancel=should_cancel)
    else:
        total_steps = 1
    checkpoint(should_cancel)
    report(on_progress, total_steps - 1, total_steps, "AI 汇总博主画像")

    posts = db.get_posts_with_analyses(creator_id, limit=window_size)
    if not posts:
        raise ValueError(f"博主 {creator['name']} 暂无可分析的作品，请先采集或同步内容。")

    sorted_by_likes = sorted(posts, key=lambda p: int(p.get("likes_count") or 0), reverse=True)
    avg_likes = sum(int(p.get("likes_count") or 0) for p in posts) / len(posts)
    avg_comments = sum(int(p.get("comments_count") or 0) for p in posts) / len(posts)

    post_summaries: list[str] = []
    for idx, p in enumerate(sorted_by_likes, start=1):
        post_summaries.append(
            "\n".join(
                [
                    f"### {idx}. {p.get('title') or p.get('post_uid')} ({p.get('published_at') or '未知时间'})",
                    f"- 互动: 赞 {p.get('likes_count', 0)} | 评 {p.get('comments_count', 0)} | 藏 {p.get('collects_count', 0)} | 转 {p.get('shares_count', 0)}",
                    f"- Hook: {p.get('title_hook') or '无'}",
                    f"- 核心论点: {p.get('core_thesis') or (p.get('content') or '')[:160]}",
                    f"- 叙事结构: {p.get('narrative_structure') or '无'}",
                    f"- 情绪价值: {p.get('emotional_value') or '无'}",
                ]
            )
        )

    user_prompt = "\n".join(
        [
            f"博主：{creator['name']}（平台：{creator['platform']}）",
            f"样本数量：{len(posts)} 篇（按点赞从高到低排列）",
            f"平均点赞：{avg_likes:.1f}，平均评论：{avg_comments:.1f}",
            "",
            "\n\n".join(post_summaries)[:20000],
        ]
    )

    parsed = client.complete_json(
        system_prompt=_REDUCE_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        temperature=0.2,
    )
    checkpoint(should_cancel)

    topic_dist = parsed.get("topic_distribution")
    if not isinstance(topic_dist, dict):
        topic_dist = {}
    posting_cadence = str(parsed.get("posting_cadence") or "")
    hit_vs_flop = str(parsed.get("hit_vs_flop_insights") or "")
    full_md = _render_creator_profile_markdown(creator, len(posts), parsed)

    profile_id = db.save_creator_profile(
        creator_id=creator_id,
        window_post_count=len(posts),
        topic_distribution=topic_dist,
        posting_cadence=posting_cadence,
        hit_vs_flop_insights=hit_vs_flop,
        full_markdown=full_md,
        model_name=getattr(client, "model", settings.llm_model),
    )

    creator_dir = settings.report_dir / _safe_filename(str(creator.get("name") or "creator"))
    creator_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    md_path = creator_dir / f"profile_{ts_tag}.md"
    md_path.write_text(full_md, encoding="utf-8")

    return {
        "profile_id": profile_id,
        "creator_id": creator_id,
        "creator_name": creator["name"],
        "window_post_count": len(posts),
        "topic_distribution": topic_dist,
        "posting_cadence": posting_cadence,
        "hit_vs_flop_insights": hit_vs_flop,
        "markdown_path": str(md_path),
        "full_markdown": full_md,
    }
