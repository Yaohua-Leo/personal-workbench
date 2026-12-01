"""Bridge between NanmiCoder/MediaCrawler SQLite output and workbench.db."""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from workbench.db import WorkbenchDB


@dataclass(frozen=True, slots=True)
class PlatformTableSpec:
    """Mapping from a MediaCrawler platform's SQLite schema to unified creator_posts fields."""

    platform: str
    post_table: str
    post_id_col: str
    title_col: str | None
    content_col: str
    url_col: str
    time_col: str
    likes_col: str | None
    comments_col: str | None
    shares_col: str | None
    collects_col: str | None
    media_type_col: str | None
    creator_name_col: str
    comment_table: str
    comment_fk_col: str
    comment_author_col: str
    comment_like_col: str | None
    comment_time_col: str


PLATFORM_SPECS: dict[str, PlatformTableSpec] = {
    "xhs": PlatformTableSpec(
        platform="xhs",
        post_table="xhs_note",
        post_id_col="note_id",
        title_col="title",
        content_col="desc",
        url_col="note_url",
        time_col="time",
        likes_col="liked_count",
        comments_col="comment_count",
        shares_col="share_count",
        collects_col="collected_count",
        media_type_col="type",
        creator_name_col="nickname",
        comment_table="xhs_note_comment",
        comment_fk_col="note_id",
        comment_author_col="nickname",
        comment_like_col="like_count",
        comment_time_col="create_time",
    ),
    "dy": PlatformTableSpec(
        platform="dy",
        post_table="douyin_aweme",
        post_id_col="aweme_id",
        title_col="title",
        content_col="desc",
        url_col="aweme_url",
        time_col="create_time",
        likes_col="liked_count",
        comments_col="comment_count",
        shares_col="share_count",
        collects_col="collected_count",
        media_type_col="aweme_type",
        creator_name_col="nickname",
        comment_table="douyin_aweme_comment",
        comment_fk_col="aweme_id",
        comment_author_col="nickname",
        comment_like_col="like_count",
        comment_time_col="create_time",
    ),
    "bili": PlatformTableSpec(
        platform="bili",
        post_table="bilibili_video",
        post_id_col="video_id",
        title_col="title",
        content_col="desc",
        url_col="video_url",
        time_col="create_time",
        likes_col="liked_count",
        comments_col="video_comment",
        shares_col="video_share_count",
        collects_col="video_favorite_count",
        media_type_col="video_type",
        creator_name_col="nickname",
        comment_table="bilibili_video_comment",
        comment_fk_col="video_id",
        comment_author_col="nickname",
        comment_like_col="like_count",
        comment_time_col="create_time",
    ),
    "ks": PlatformTableSpec(
        platform="ks",
        post_table="kuaishou_video",
        post_id_col="video_id",
        title_col="title",
        content_col="desc",
        url_col="video_url",
        time_col="create_time",
        likes_col="liked_count",
        comments_col=None,
        shares_col=None,
        collects_col=None,
        media_type_col="video_type",
        creator_name_col="nickname",
        comment_table="kuaishou_video_comment",
        comment_fk_col="video_id",
        comment_author_col="nickname",
        comment_like_col=None,
        comment_time_col="create_time",
    ),
    "wb": PlatformTableSpec(
        platform="wb",
        post_table="weibo_note",
        post_id_col="note_id",
        title_col=None,
        content_col="content",
        url_col="note_url",
        time_col="create_time",
        likes_col="liked_count",
        comments_col="comments_count",
        shares_col="shared_count",
        collects_col=None,
        media_type_col=None,
        creator_name_col="nickname",
        comment_table="weibo_note_comment",
        comment_fk_col="note_id",
        comment_author_col="nickname",
        comment_like_col="comment_like_count",
        comment_time_col="create_time",
    ),
    "tieba": PlatformTableSpec(
        platform="tieba",
        post_table="tieba_note",
        post_id_col="note_id",
        title_col="title",
        content_col="desc",
        url_col="note_url",
        time_col="publish_time",
        likes_col=None,
        comments_col="total_replay_num",
        shares_col=None,
        collects_col=None,
        media_type_col=None,
        creator_name_col="user_nickname",
        comment_table="tieba_comment",
        comment_fk_col="note_id",
        comment_author_col="user_nickname",
        comment_like_col=None,
        comment_time_col="publish_time",
    ),
    "zhihu": PlatformTableSpec(
        platform="zhihu",
        post_table="zhihu_content",
        post_id_col="content_id",
        title_col="title",
        content_col="content_text",
        url_col="content_url",
        time_col="created_time",
        likes_col="voteup_count",
        comments_col="comment_count",
        shares_col=None,
        collects_col=None,
        media_type_col="content_type",
        creator_name_col="user_nickname",
        comment_table="zhihu_comment",
        comment_fk_col="content_id",
        comment_author_col="user_nickname",
        comment_like_col="like_count",
        comment_time_col="publish_time",
    ),
}


def parse_metric_count(value: Any) -> int:
    """Parse numeric metric strings like '1.2万', '3.5k', or '42' into integers."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().replace(",", "").replace("+", "")
    if not text:
        return 0
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([万w千k亿]?)$", text, re.IGNORECASE)
    if not match:
        digits = re.search(r"\d+", text)
        return int(digits.group(0)) if digits else 0
    num = float(match.group(1))
    unit = match.group(2).lower()
    multiplier = {"万": 10_000, "w": 10_000, "千": 1_000, "k": 1_000, "亿": 100_000_000}.get(unit, 1)
    return max(0, int(num * multiplier))


def format_timestamp(value: Any) -> str:
    """Normalize epoch seconds/millis or string timestamps into ISO-8601 strings."""
    if value is None:
        return ""
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        ts = float(value)
        if ts <= 0:
            return ""
        if ts > 1_000_000_000_000:
            ts /= 1000.0
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    return str(value).strip()


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _fetch_top_comments(
    mc_conn: sqlite3.Connection,
    tables: set[str],
    spec: PlatformTableSpec,
    post_uid: str,
    limit: int,
) -> list[dict[str, Any]]:
    if spec.comment_table not in tables:
        return []
    rows = mc_conn.execute(
        f"SELECT * FROM {spec.comment_table} WHERE {spec.comment_fk_col} = ?",
        (post_uid,),
    ).fetchall()
    comments = []
    for row in rows:
        row_dict = dict(row)
        likes = parse_metric_count(row_dict.get(spec.comment_like_col)) if spec.comment_like_col else 0
        comments.append(
            {
                "comment_id": str(row_dict.get("comment_id") or ""),
                "author": str(row_dict.get(spec.comment_author_col) or ""),
                "content": str(row_dict.get("content") or ""),
                "likes_count": likes,
                "published_at": format_timestamp(row_dict.get(spec.comment_time_col)),
            }
        )
    comments.sort(key=lambda item: item["likes_count"], reverse=True)
    return comments[:limit]


def sync_from_mediacrawler_sqlite(
    workbench_db: WorkbenchDB,
    mc_sqlite_path: Path | str,
    *,
    platforms: list[str] | None = None,
    top_comments_limit: int = 10,
) -> dict[str, Any]:
    """Sync scraped posts and top comments from MediaCrawler's SQLite DB into workbench.db."""
    mc_path = Path(mc_sqlite_path)
    if not mc_path.exists():
        raise FileNotFoundError(f"MediaCrawler SQLite 数据库不存在: {mc_path}")

    workbench_db.init_schema()
    target_platforms = platforms or list(PLATFORM_SPECS.keys())

    mc_conn = sqlite3.connect(mc_path)
    mc_conn.row_factory = sqlite3.Row
    try:
        tables = _existing_tables(mc_conn)
        total_posts = 0
        creators_seen: set[tuple[str, str]] = set()
        per_platform: dict[str, int] = {}

        for platform in target_platforms:
            spec = PLATFORM_SPECS.get(platform)
            if not spec or spec.post_table not in tables:
                continue

            rows = mc_conn.execute(f"SELECT * FROM {spec.post_table}").fetchall()
            synced_for_platform = 0
            for row in rows:
                data = dict(row)
                post_uid = str(data.get(spec.post_id_col) or "").strip()
                if not post_uid:
                    continue

                creator_uid = str(data.get("creator_hash") or f"{platform}_unknown").strip()
                creator_name = str(data.get(spec.creator_name_col) or creator_uid).strip()
                creator_id = workbench_db.upsert_creator(
                    platform=platform,
                    creator_uid=creator_uid,
                    name=creator_name,
                    fetch_mode="mediacrawler",
                )
                creators_seen.add((platform, creator_uid))

                content = str(data.get(spec.content_col) or "").strip()
                title = (
                    str(data.get(spec.title_col) or "").strip()
                    if spec.title_col
                    else content[:60]
                )
                media_raw = str(data.get(spec.media_type_col) or "").lower() if spec.media_type_col else ""
                media_type = "video" if "video" in media_raw or platform in ("bili", "dy", "ks") else "article"
                top_comments = _fetch_top_comments(
                    mc_conn, tables, spec, post_uid, top_comments_limit
                )

                workbench_db.upsert_creator_post(
                    creator_id=creator_id,
                    platform=platform,
                    post_uid=post_uid,
                    title=title,
                    content=content,
                    post_url=str(data.get(spec.url_col) or ""),
                    media_type=media_type,
                    published_at=format_timestamp(data.get(spec.time_col)),
                    likes_count=parse_metric_count(data.get(spec.likes_col)) if spec.likes_col else 0,
                    comments_count=parse_metric_count(data.get(spec.comments_col)) if spec.comments_col else 0,
                    shares_count=parse_metric_count(data.get(spec.shares_col)) if spec.shares_col else 0,
                    collects_count=parse_metric_count(data.get(spec.collects_col)) if spec.collects_col else 0,
                    top_comments=top_comments,
                    raw_payload=data,
                )
                synced_for_platform += 1
                total_posts += 1

            per_platform[platform] = synced_for_platform

        return {
            "creators_synced": len(creators_seen),
            "posts_synced": total_posts,
            "per_platform": per_platform,
        }
    finally:
        mc_conn.close()


# MediaCrawler (NanmiCoder) only accepts cookies via `--cookies` or config/base_config.py; it does not read
# an environment variable. To keep cookies out of the process command line, we start MediaCrawler through a tiny
# bootstrap that moves the cookie string from this env var into `config.COOKIES` *before* MediaCrawler's
# `cmd_arg` module is imported (its `--cookies` default is `config.COOKIES`), then runs main.py unchanged.
MEDIACRAWLER_COOKIE_ENV = "WORKBENCH_MC_COOKIES"

MEDIACRAWLER_COOKIE_BOOTSTRAP = (
    "import os, runpy, sys\n"
    "sys.argv = ['main.py'] + sys.argv[1:]\n"
    f"_c = os.environ.pop('{MEDIACRAWLER_COOKIE_ENV}', '')\n"
    "if _c:\n"
    "    import config\n"
    "    config.COOKIES = _c\n"
    "    try:\n"
    "        from config import base_config as _bc\n"
    "        _bc.COOKIES = _c\n"
    "    except Exception:\n"
    "        pass\n"
    "runpy.run_path('main.py', run_name='__main__')\n"
)


def mediacrawler_launch_prefix(py_exe: Path | str, *, cookies: str = "") -> tuple[list[str], dict[str, str]]:
    """Return (argv prefix, extra env) to start MediaCrawler, passing cookies via env instead of argv."""
    cleaned = (cookies or "").strip()
    if cleaned:
        return [str(py_exe), "-c", MEDIACRAWLER_COOKIE_BOOTSTRAP], {MEDIACRAWLER_COOKIE_ENV: cleaned}
    return [str(py_exe), "main.py"], {}


def mediacrawler_python_executable(mc_root: Path) -> Path:
    """Locate MediaCrawler's isolated Python interpreter."""
    win_py = mc_root / ".venv" / "Scripts" / "python.exe"
    if win_py.exists():
        return win_py
    posix_py = mc_root / ".venv" / "bin" / "python"
    if posix_py.exists():
        return posix_py
    raise FileNotFoundError(
        f"未找到 MediaCrawler 的独立虚拟环境: {mc_root / '.venv'}，请先在该目录运行 `uv sync --python 3.11`。"
    )


def run_mediacrawler(
    mc_root: Path,
    *,
    platform: str,
    crawler_type: str = "creator",
    login_type: str = "qrcode",
    creator_id: str | None = None,
    specified_id: str | None = None,
    keywords: str | None = None,
    max_notes: int | None = None,
    extra_args: list[str] | None = None,
) -> int:
    """Invoke MediaCrawler with SQLite output enabled."""
    if platform not in PLATFORM_SPECS:
        raise ValueError(f"不支持的平台: {platform}，可选: {', '.join(PLATFORM_SPECS)}")

    py_exe = mediacrawler_python_executable(mc_root)
    cmd = [
        str(py_exe),
        "main.py",
        "--platform",
        platform,
        "--lt",
        login_type,
        "--type",
        crawler_type,
        "--save_data_option",
        "sqlite",
    ]
    if creator_id:
        cmd.extend(["--creator_id", creator_id])
    if specified_id:
        cmd.extend(["--specified_id", specified_id])
    if keywords:
        cmd.extend(["--keywords", keywords])
    if max_notes is not None and max_notes > 0:
        cmd.extend(["--crawler_max_notes_count", str(max_notes)])
    if extra_args:
        cmd.extend(extra_args)

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(cmd, cwd=mc_root, env=env, check=False)
    return proc.returncode
