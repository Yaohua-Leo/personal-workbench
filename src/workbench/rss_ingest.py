"""Lightweight RSS / Atom / JSON Feed ingestion (RSSHub & WeWe-RSS)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser
import httpx
from bs4 import BeautifulSoup

from workbench.db import WorkbenchDB

logger = logging.getLogger(__name__)


def _html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator="\n")
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _normalize_feed_time(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        return dt.astimezone().isoformat(timespec="seconds")
    except Exception:
        return raw


def _infer_media_type(url: str, content: str) -> str:
    lowered = url.lower()
    if any(host in lowered for host in ("bilibili.com/video", "youtube.com/watch", "youtu.be/", "douyin.com/video")):
        return "video"
    if "<video" in content.lower():
        return "video"
    return "article"


def parse_feed_entries(feed_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Parse RSS, Atom, or JSON Feed text into (feed_title, normalized_entries)."""
    stripped = feed_text.lstrip()
    if stripped.startswith("{"):
        data = json.loads(stripped)
        feed_title = str(data.get("title") or "").strip()
        items: list[dict[str, Any]] = []
        for raw_item in data.get("items") or []:
            if not isinstance(raw_item, dict):
                continue
            url = str(raw_item.get("url") or raw_item.get("external_url") or "").strip()
            uid = str(raw_item.get("id") or url).strip()
            title = str(raw_item.get("title") or "").strip()
            raw_content = str(raw_item.get("content_text") or raw_item.get("content_html") or raw_item.get("summary") or "")
            content = _html_to_text(raw_content) if "<" in raw_content else raw_content.strip()
            pub = str(raw_item.get("date_published") or raw_item.get("date_modified") or "").strip()
            if uid:
                items.append(
                    {
                        "post_uid": uid,
                        "title": title,
                        "content": content,
                        "post_url": url,
                        "published_at": pub,
                        "media_type": _infer_media_type(url, raw_content),
                        "raw_payload": raw_item,
                    }
                )
        return feed_title, items

    parsed = feedparser.parse(feed_text)
    feed_title = str(getattr(parsed.feed, "title", "") or "").strip()
    items = []
    for entry in parsed.entries:
        url = str(entry.get("link") or "").strip()
        uid = str(entry.get("id") or entry.get("guid") or url).strip()
        if not uid:
            uid = hashlib.sha256(f"{entry.get('title','')}|{entry.get('published','')}".encode("utf-8")).hexdigest()[:24]
        raw_html = ""
        if entry.get("content"):
            raw_html = str(entry["content"][0].get("value") or "")
        elif entry.get("summary"):
            raw_html = str(entry.get("summary") or "")
        content = _html_to_text(raw_html)
        pub = _normalize_feed_time(str(entry.get("published") or entry.get("updated") or ""))
        items.append(
            {
                "post_uid": uid,
                "title": str(entry.get("title") or "").strip(),
                "content": content,
                "post_url": url,
                "published_at": pub,
                "media_type": _infer_media_type(url, raw_html),
                "raw_payload": {k: v for k, v in dict(entry).items() if isinstance(v, (str, int, float, bool))},
            }
        )
    return feed_title, items


def infer_platform_from_feed_url(feed_url: str, fetch_mode: str) -> str:
    """Best-effort platform guess from an RSSHub or WeWe-RSS feed URL."""
    if fetch_mode == "wewe_rss":
        return "wechat_mp"
    lowered = feed_url.lower()
    for key, platform in (
        ("bilibili", "bili"),
        ("zhihu", "zhihu"),
        ("weibo", "wb"),
        ("xiaohongshu", "xhs"),
        ("douyin", "dy"),
        ("youtube", "youtube"),
        ("twitter", "x"),
    ):
        if key in lowered:
            return platform
    return "rss"


def register_rss_creator(
    db: WorkbenchDB,
    *,
    name: str,
    feed_url: str,
    platform: str = "",
    fetch_mode: str = "rsshub",
) -> int:
    """Register or update an RSS/WeWe-RSS tracked creator."""
    cleaned_url = feed_url.strip()
    if not cleaned_url:
        raise ValueError("RSS 订阅地址不能为空")
    resolved_platform = platform.strip() or infer_platform_from_feed_url(cleaned_url, fetch_mode)
    uid = "rss_" + hashlib.sha256(cleaned_url.encode("utf-8")).hexdigest()[:16]
    return db.upsert_creator(
        platform=resolved_platform,
        creator_uid=uid,
        name=name.strip() or resolved_platform,
        profile_url=cleaned_url,
        fetch_mode=fetch_mode,
        enabled=True,
    )


def sync_rss_creator(
    db: WorkbenchDB,
    creator: dict[str, Any],
    *,
    http_client: httpx.Client | None = None,
) -> int:
    """Fetch a single RSS creator's feed and upsert entries into creator_posts."""
    feed_url = str(creator.get("profile_url") or "").strip()
    if not feed_url:
        return 0

    own_client = http_client is None
    client = http_client or httpx.Client(timeout=20.0, follow_redirects=True)
    try:
        resp = client.get(feed_url)
        resp.raise_for_status()
        feed_title, entries = parse_feed_entries(resp.text)
    finally:
        if own_client:
            client.close()

    if feed_title and (not creator.get("name") or creator["name"] == creator.get("platform")):
        db.upsert_creator(
            platform=str(creator["platform"]),
            creator_uid=str(creator["creator_uid"]),
            name=feed_title,
            profile_url=feed_url,
            fetch_mode=str(creator.get("fetch_mode") or "rsshub"),
            enabled=bool(creator.get("enabled", 1)),
        )

    count = 0
    for item in entries:
        db.upsert_creator_post(
            creator_id=int(creator["id"]),
            platform=str(creator["platform"]),
            post_uid=item["post_uid"],
            title=item["title"],
            content=item["content"],
            post_url=item["post_url"],
            media_type=item["media_type"],
            published_at=item["published_at"],
            raw_payload=item["raw_payload"],
        )
        count += 1
    return count


def sync_all_rss_creators(
    db: WorkbenchDB,
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Sync all enabled rsshub and wewe_rss creators into workbench.db."""
    db.init_schema()
    creators = [
        c
        for c in db.list_creators(enabled_only=True)
        if c.get("fetch_mode") in ("rsshub", "wewe_rss")
    ]
    total_posts = 0
    errors: list[dict[str, str]] = []
    synced_creators = 0

    own_client = http_client is None
    client = http_client or httpx.Client(timeout=20.0, follow_redirects=True)
    try:
        for creator in creators:
            try:
                cnt = sync_rss_creator(db, creator, http_client=client)
                total_posts += cnt
                synced_creators += 1
            except Exception as exc:
                logger.warning("RSS sync failed for %s (%s): %s", creator["name"], creator["profile_url"], exc)
                errors.append({"creator": str(creator["name"]), "error": str(exc)})
    finally:
        if own_client:
            client.close()

    return {
        "creators_checked": len(creators),
        "creators_synced": synced_creators,
        "posts_synced": total_posts,
        "errors": errors,
    }
