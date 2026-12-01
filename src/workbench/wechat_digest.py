"""WeChat message denoising, OpenAI-compatible hourly summarization, Markdown archiving, and alerts."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from openai import OpenAI

from workbench.config import Settings
from workbench.db import WorkbenchDB, now_iso
from workbench.llm_client import OpenAICompatClient, RetryPolicy, parse_json_object
from workbench.progress import CancelCheck, ProgressCallback, checkpoint, report

logger = logging.getLogger(__name__)

_PURE_STICKER_RE = re.compile(r"^(?:\[[^\[\]]{1,12}\]\s*)+$")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_SYSTEM_NOISE_KEYWORDS = (
    "撤回了一条消息",
    "拍了拍",
    "加入了群聊",
    "移出了群聊",
    "修改群名为",
    "开启了朋友验证",
    "以上是打招呼的内容",
    "现在可以开始聊天了",
)
_SYSTEM_INVITE_RE = re.compile(r"邀请.{0,40}加入了?群聊")
_MEANINGFUL_MEDIA_PLACEHOLDERS = frozenset(
    {"[图片]", "[视频]", "[语音]", "[文件]", "[链接]", "[聊天记录]", "[位置]", "[小程序]", "[名片]"}
)
_TRIVIAL_ACKS = frozenset(
    {
        "1",
        "11",
        "111",
        "ok",
        "okk",
        "好",
        "好的",
        "好滴",
        "好哒",
        "收到",
        "收到谢谢",
        "嗯",
        "嗯嗯",
        "哦",
        "哦哦",
        "哈哈",
        "哈哈哈",
        "哈哈哈哈",
        "谢谢",
        "感谢",
        "辛苦",
        "辛苦了",
        "👍",
        "👌",
        "🙏",
    }
)

_SYSTEM_PROMPT = """你是一个高效严谨的中文个人助理，负责对用户过去一段时间的微信群聊与私聊消息做去噪和结构化总结。

请严格输出合法 JSON（不要输出多余解释），结构如下：
{
  "high_priority": [
    {
      "chat_name": "群聊或联系人名称",
      "sender": "发送人",
      "reason": "触发强提醒的原因（如：@我、明确指派给我的待办、时间截止点、重要文件/链接）",
      "action_item": "核心需要处理或确认的事项",
      "deadline": "提及的截止时间，若无则留空字符串",
      "time": "消息时间"
    }
  ],
  "summaries": [
    {
      "chat_name": "群聊或联系人名称",
      "message_count": 5,
      "summary": "1-3 句话概括该会话的主要讨论主题、结论或分歧",
      "key_links_or_files": ["提取的关键链接或文件名，没有则返回空数组"]
    }
  ]
}

要求：
1. 凡是标记了 [@提醒]、直接提到用户昵称、分配任务/待办、包含明确截止时间或重要文件/链接的，优先收入 high_priority。
2. 如果没有需要强提醒的内容，high_priority 返回空数组 []。
3. summaries 覆盖每个有效会话，言简意赅，不要捏造原文不存在的事实或时间。"""


class SummarizerProtocol(Protocol):
    """Interface for LLM digest generators (enables clean mocking in tests)."""

    def summarize(self, grouped_prompt: str) -> dict[str, list[dict[str, Any]]]: ...


@dataclass(slots=True)
class DigestResult:
    """Summary of a single hourly digest run."""

    digest_id: int | None
    hour_start: str
    hour_end: str
    total_pending: int
    kept_count: int
    noise_count: int
    high_priority: list[dict[str, Any]]
    summaries: list[dict[str, Any]]
    markdown_path: str = ""
    notified: bool = False
    dry_run: bool = False
    skipped: bool = False
    grouped_text: str = ""


def has_at_me(content: str, my_names: list[str]) -> bool:
    """Return True if the message mentions @所有人/@全体成员 or any configured user nickname."""
    lowered = content.lower()
    if "@所有人" in lowered or "@全体成员" in lowered:
        return True
    for name in my_names:
        cleaned = name.strip().lower()
        if cleaned and f"@{cleaned}" in lowered:
            return True
    return False


def is_noise_message(msg: dict[str, Any], my_names: list[str] | None = None) -> bool:
    """Identify low-value system notices, sticker placeholders, and trivial one-word acks."""
    content = str(msg.get("content") or "").strip()
    msg_type = str(msg.get("msg_type") or "text").lower()
    names = my_names or []

    if not content:
        return True

    # Never drop messages mentioning the user, URLs, or rich attachments
    if has_at_me(content, names) or _URL_RE.search(content):
        return False
    if msg_type in ("file", "link", "note", "voice", "merge", "image", "video"):
        return False

    if (
        msg_type == "system"
        or any(kw in content for kw in _SYSTEM_NOISE_KEYWORDS)
        or bool(_SYSTEM_INVITE_RE.search(content))
    ):
        return True

    if msg_type == "emotion":
        return True
    if content in _MEANINGFUL_MEDIA_PLACEHOLDERS:
        return False
    if _PURE_STICKER_RE.match(content):
        return True

    normalized = re.sub(r"[。！!，,\.\s]+", "", content).lower()
    return normalized in _TRIVIAL_ACKS


def filter_noise_messages(
    messages: list[dict[str, Any]],
    my_names: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split pending messages into (kept_messages, noise_messages)."""
    kept: list[dict[str, Any]] = []
    noise: list[dict[str, Any]] = []
    for msg in messages:
        if is_noise_message(msg, my_names):
            noise.append(msg)
        else:
            kept.append(msg)
    return kept, noise


def format_chat_groups(
    messages: list[dict[str, Any]],
    my_names: list[str] | None = None,
    *,
    max_content_chars: int = 800,
) -> list[tuple[str, str]]:
    """Group messages by chat_name and format into prompt chunks."""
    names = my_names or []
    grouped: dict[str, list[str]] = {}
    for msg in messages:
        chat_name = str(msg.get("chat_name") or "未知会话")
        sender = str(msg.get("sender") or "未知")
        msg_type = str(msg.get("msg_type") or "text")
        ts = str(msg.get("received_at") or "")
        hhmm = ts[11:16] if len(ts) >= 16 else ts
        content = str(msg.get("content") or "").strip()
        if len(content) > max_content_chars:
            content = content[:max_content_chars] + "...(截断)"

        flags: list[str] = []
        if msg_type not in ("text", "unknown"):
            flags.append(msg_type)
        if has_at_me(content, names):
            flags.append("@提醒")
        flag_str = f" [{'|'.join(flags)}]" if flags else ""
        line = f"[{hhmm}] {sender}{flag_str}: {content}"
        grouped.setdefault(chat_name, []).append(line)

    formatted: list[tuple[str, str]] = []
    for chat_name, lines in grouped.items():
        block = f"### 会话: {chat_name}（共 {len(lines)} 条）\n" + "\n".join(lines)
        formatted.append((chat_name, block))
    return formatted


def chunk_chat_blocks(
    blocks: list[tuple[str, str]],
    *,
    max_chars_per_chunk: int = 18000,
) -> list[str]:
    """Pack formatted chat blocks into bounded prompt strings."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for _, block in blocks:
        if current and current_len + len(block) + 2 > max_chars_per_chunk:
            chunks.append("\n\n".join(current))
            current = [block]
            current_len = len(block)
        else:
            current.append(block)
            current_len += len(block) + 2

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def parse_digest_json(raw_text: str) -> dict[str, list[dict[str, Any]]]:
    """Parse structured JSON from an LLM response, tolerating markdown code fences."""
    data = parse_json_object(raw_text)
    high_priority = data.get("high_priority") or []
    summaries = data.get("summaries") or []
    if not isinstance(high_priority, list) or not isinstance(summaries, list):
        raise ValueError("LLM 返回 JSON 的 high_priority 和 summaries 必须是数组")

    return {
        "high_priority": [item for item in high_priority if isinstance(item, dict)],
        "summaries": [item for item in summaries if isinstance(item, dict)],
    }


class OpenAICompatSummarizer:
    """Summarize grouped WeChat messages via an OpenAI-compatible chat completions API."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        client: OpenAI | None = None,
        timeout: float = 90.0,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._llm = OpenAICompatClient(
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout=timeout,
            client=client,
            retry=retry,
        )

    def summarize(self, grouped_prompt: str) -> dict[str, list[dict[str, Any]]]:
        data = self._llm.complete_json(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=f"以下是本时段去噪后的微信消息记录：\n\n{grouped_prompt}",
            temperature=0.2,
        )
        high_priority = data.get("high_priority") or []
        summaries = data.get("summaries") or []
        if not isinstance(high_priority, list) or not isinstance(summaries, list):
            raise ValueError("LLM 返回 JSON 的 high_priority 和 summaries 必须是数组")
        return {
            "high_priority": [item for item in high_priority if isinstance(item, dict)],
            "summaries": [item for item in summaries if isinstance(item, dict)],
        }


def render_digest_markdown(
    *,
    hour_start: str,
    hour_end: str,
    total_pending: int,
    kept_count: int,
    noise_count: int,
    high_priority: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
) -> str:
    """Render an hourly WeChat digest into a readable Markdown report."""
    lines = [
        f"# 微信消息简报（{hour_start} ~ {hour_end}）",
        "",
        f"- 原始待处理消息：{total_pending} 条",
        f"- 去噪过滤：{noise_count} 条 | 有效分析：{kept_count} 条",
        "",
        "## 强提醒（需要关注）",
        "",
    ]
    if not high_priority:
        lines.append("- 本时段无高优先级待办或 `@我` 提醒。")
    else:
        for item in high_priority:
            chat = item.get("chat_name", "未知会话")
            sender = item.get("sender", "未知")
            reason = item.get("reason", "")
            action = item.get("action_item", "")
            deadline = item.get("deadline", "")
            msg_time = item.get("time", "")
            suffix = f" | 截止: {deadline}" if deadline else ""
            time_str = f" ({msg_time})" if msg_time else ""
            lines.append(f"- **[{chat}] {sender}**{time_str} — {reason}：{action}{suffix}")

    lines.extend(["", "## 各会话摘要", ""])
    if not summaries:
        lines.append("- 本时段无有效会话摘要。")
    else:
        for item in summaries:
            chat = item.get("chat_name", "未知会话")
            cnt = item.get("message_count", "")
            cnt_label = f"（{cnt} 条）" if cnt != "" else ""
            summary = item.get("summary", "")
            lines.append(f"### {chat}{cnt_label}")
            lines.append(summary)
            links = item.get("key_links_or_files") or []
            if links:
                lines.append("关键文件/链接：" + "、".join(str(x) for x in links))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_digest_markdown(digest_dir: Path, hour_end: str, markdown_text: str) -> Path:
    """Write digest Markdown under output/wechat_digests/YYYY-MM-DD/digest_HHMMSS.md."""
    try:
        dt = datetime.fromisoformat(hour_end)
    except ValueError:
        dt = datetime.now().astimezone()
    day_dir = digest_dir / dt.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    out_path = day_dir / f"digest_{dt.strftime('%H%M%S')}.md"
    out_path.write_text(markdown_text, encoding="utf-8")
    return out_path


def notify_high_priority(high_priority: list[dict[str, Any]]) -> bool:
    """Show a Windows toast notification when high-priority WeChat items exist."""
    if not high_priority:
        return False
    first = high_priority[0]
    preview = f"[{first.get('chat_name', '')}] {first.get('action_item', '')}"
    if len(high_priority) > 1:
        msg = f"{preview}\n另有 {len(high_priority) - 1} 条强提醒，请查看工作台简报。"
    else:
        msg = preview

    try:
        from winotify import Notification

        toast = Notification(
            app_id="本地AI工作台",
            title=f"微信强提醒（{len(high_priority)} 条）",
            msg=msg[:240],
        )
        toast.show()
        return True
    except Exception as exc:
        logger.warning("Windows toast notification skipped: %s", exc)
        return False


def _normalize_iso_boundary(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.isoformat(timespec="seconds")
    except ValueError:
        return raw


def run_hourly_digest(
    db: WorkbenchDB,
    settings: Settings,
    *,
    summarizer: SummarizerProtocol | None = None,
    since_iso: str | None = None,
    until_iso: str | None = None,
    chat_names: list[str] | None = None,
    include_summarized: bool = False,
    dry_run: bool = False,
    notify: bool = True,
    on_progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
) -> DigestResult:
    """Run the full hourly WeChat denoising + AI digest + archive pipeline.

    ``on_progress(current, total, text)`` and ``should_cancel()`` are optional hooks used by the
    dashboard's background jobs; cancellation is honoured between LLM chunks and before anything
    is written, so a canceled run never leaves a half-saved digest.
    """
    db.init_schema()
    norm_since = _normalize_iso_boundary(since_iso)
    norm_until = _normalize_iso_boundary(until_iso)
    pending = db.get_pending_wechat_messages(
        since_iso=norm_since,
        until_iso=norm_until,
        chat_names=chat_names,
        include_summarized=include_summarized,
        limit=2000,
    )
    window_end = norm_until or now_iso()
    window_start = norm_since or (pending[0]["received_at"] if pending else window_end)

    if not pending:
        return DigestResult(
            digest_id=None,
            hour_start=window_start,
            hour_end=window_end,
            total_pending=0,
            kept_count=0,
            noise_count=0,
            high_priority=[],
            summaries=[],
            dry_run=dry_run,
            skipped=True,
        )

    kept, noise = filter_noise_messages(pending, settings.my_name_list)
    blocks = format_chat_groups(kept, settings.my_name_list)
    grouped_text = "\n\n".join(block for _, block in blocks)

    if dry_run:
        return DigestResult(
            digest_id=None,
            hour_start=window_start,
            hour_end=window_end,
            total_pending=len(pending),
            kept_count=len(kept),
            noise_count=len(noise),
            high_priority=[],
            summaries=[],
            dry_run=True,
            skipped=not bool(kept),
            grouped_text=grouped_text,
        )

    noise_ids = [int(m["id"]) for m in noise]
    if not kept:
        db.mark_messages_noise(noise_ids)
        return DigestResult(
            digest_id=None,
            hour_start=window_start,
            hour_end=window_end,
            total_pending=len(pending),
            kept_count=0,
            noise_count=len(noise),
            high_priority=[],
            summaries=[],
            skipped=True,
        )

    checkpoint(should_cancel)
    llm = summarizer or OpenAICompatSummarizer(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        timeout=max(1.0, float(getattr(settings, "llm_timeout_seconds", 90.0))),
        retry=RetryPolicy.from_settings(settings),
    )

    all_high_priority: list[dict[str, Any]] = []
    all_summaries: list[dict[str, Any]] = []
    chunks = chunk_chat_blocks(blocks)
    total_steps = len(chunks) + 1
    for index, chunk in enumerate(chunks, start=1):
        checkpoint(should_cancel)
        report(on_progress, index - 1, total_steps, f"AI 归纳第 {index}/{len(chunks)} 段（{len(kept)} 条有效消息）")
        parsed = llm.summarize(chunk)
        all_high_priority.extend(parsed["high_priority"])
        all_summaries.extend(parsed["summaries"])

    checkpoint(should_cancel)
    report(on_progress, len(chunks), total_steps, "写入简报与归档")

    md_text = render_digest_markdown(
        hour_start=window_start,
        hour_end=window_end,
        total_pending=len(pending),
        kept_count=len(kept),
        noise_count=len(noise),
        high_priority=all_high_priority,
        summaries=all_summaries,
    )
    md_path = write_digest_markdown(settings.digest_dir, window_end, md_text)

    kept_ids = [int(m["id"]) for m in kept]
    digest_id = db.save_hourly_digest(
        hour_start=window_start,
        hour_end=window_end,
        high_priority=all_high_priority,
        summaries=all_summaries,
        message_count=len(kept),
        markdown_path=str(md_path),
        message_ids=kept_ids,
    )
    if noise_ids:
        db.mark_messages_noise(noise_ids)

    notified = notify_high_priority(all_high_priority) if notify else False
    return DigestResult(
        digest_id=digest_id,
        hour_start=window_start,
        hour_end=window_end,
        total_pending=len(pending),
        kept_count=len(kept),
        noise_count=len(noise),
        high_priority=all_high_priority,
        summaries=all_summaries,
        markdown_path=str(md_path),
        notified=notified,
    )
