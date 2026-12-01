"""SQLite database schema, WAL/FTS5 initialization, and repository helpers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit


def sanitize_http_url(url: str | None) -> str:
    """Keep only absolute http(s) URLs; anything else (javascript:, data:, file:, relative) becomes ''."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    if parts.scheme.lower() in ("http", "https") and parts.netloc:
        return cleaned
    return ""


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS wechat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_uid TEXT NOT NULL UNIQUE,
    chat_name TEXT NOT NULL,
    chat_type TEXT NOT NULL DEFAULT 'unknown',
    sender TEXT NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'text',
    content TEXT NOT NULL DEFAULT '',
    raw_json TEXT,
    received_at TEXT NOT NULL,
    summarized INTEGER NOT NULL DEFAULT 0,
    digest_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_wechat_messages_pending
    ON wechat_messages (summarized, received_at);

CREATE INDEX IF NOT EXISTS idx_wechat_messages_chat_time
    ON wechat_messages (chat_name, received_at);

CREATE TABLE IF NOT EXISTS wechat_hourly_digests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hour_start TEXT NOT NULL,
    hour_end TEXT NOT NULL,
    high_priority_json TEXT NOT NULL DEFAULT '[]',
    summaries_json TEXT NOT NULL DEFAULT '[]',
    message_count INTEGER NOT NULL DEFAULT 0,
    markdown_path TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (hour_start, hour_end)
);

CREATE TABLE IF NOT EXISTS creators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    creator_uid TEXT NOT NULL,
    name TEXT NOT NULL,
    profile_url TEXT NOT NULL DEFAULT '',
    fetch_mode TEXT NOT NULL DEFAULT 'mediacrawler',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_fetched_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (platform, creator_uid)
);

CREATE TABLE IF NOT EXISTS creator_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    post_uid TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    transcript TEXT NOT NULL DEFAULT '',
    post_url TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT 'article',
    published_at TEXT DEFAULT '',
    likes_count INTEGER NOT NULL DEFAULT 0,
    comments_count INTEGER NOT NULL DEFAULT 0,
    shares_count INTEGER NOT NULL DEFAULT 0,
    collects_count INTEGER NOT NULL DEFAULT 0,
    top_comments_json TEXT NOT NULL DEFAULT '[]',
    raw_json TEXT,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (platform, post_uid)
);

CREATE INDEX IF NOT EXISTS idx_creator_posts_creator_pub
    ON creator_posts (creator_id, published_at DESC);

CREATE TABLE IF NOT EXISTS post_analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL UNIQUE REFERENCES creator_posts(id) ON DELETE CASCADE,
    title_hook TEXT NOT NULL DEFAULT '',
    core_thesis TEXT NOT NULL DEFAULT '',
    narrative_structure TEXT NOT NULL DEFAULT '',
    emotional_value TEXT NOT NULL DEFAULT '',
    comment_pain_points_json TEXT NOT NULL DEFAULT '[]',
    full_markdown TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS creator_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    window_post_count INTEGER NOT NULL DEFAULT 0,
    topic_distribution_json TEXT NOT NULL DEFAULT '{}',
    posting_cadence TEXT NOT NULL DEFAULT '',
    hit_vs_flop_insights TEXT NOT NULL DEFAULT '',
    full_markdown TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- FTS5 trigram indexes for fast substring search across Chinese & English text
CREATE VIRTUAL TABLE IF NOT EXISTS wechat_messages_fts USING fts5(
    chat_name,
    sender,
    content,
    content='wechat_messages',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_wechat_messages_ai AFTER INSERT ON wechat_messages BEGIN
    INSERT INTO wechat_messages_fts(rowid, chat_name, sender, content)
    VALUES (new.id, new.chat_name, new.sender, new.content);
END;

CREATE TRIGGER IF NOT EXISTS trg_wechat_messages_ad AFTER DELETE ON wechat_messages BEGIN
    INSERT INTO wechat_messages_fts(wechat_messages_fts, rowid, chat_name, sender, content)
    VALUES ('delete', old.id, old.chat_name, old.sender, old.content);
END;

CREATE TRIGGER IF NOT EXISTS trg_wechat_messages_au AFTER UPDATE ON wechat_messages BEGIN
    INSERT INTO wechat_messages_fts(wechat_messages_fts, rowid, chat_name, sender, content)
    VALUES ('delete', old.id, old.chat_name, old.sender, old.content);
    INSERT INTO wechat_messages_fts(rowid, chat_name, sender, content)
    VALUES (new.id, new.chat_name, new.sender, new.content);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS creator_posts_fts USING fts5(
    title,
    content,
    transcript,
    content='creator_posts',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_creator_posts_ai AFTER INSERT ON creator_posts BEGIN
    INSERT INTO creator_posts_fts(rowid, title, content, transcript)
    VALUES (new.id, new.title, new.content, new.transcript);
END;

CREATE TRIGGER IF NOT EXISTS trg_creator_posts_ad AFTER DELETE ON creator_posts BEGIN
    INSERT INTO creator_posts_fts(creator_posts_fts, rowid, title, content, transcript)
    VALUES ('delete', old.id, old.title, old.content, old.transcript);
END;

CREATE TRIGGER IF NOT EXISTS trg_creator_posts_au AFTER UPDATE ON creator_posts BEGIN
    INSERT INTO creator_posts_fts(creator_posts_fts, rowid, title, content, transcript)
    VALUES ('delete', old.id, old.title, old.content, old.transcript);
    INSERT INTO creator_posts_fts(rowid, title, content, transcript)
    VALUES (new.id, new.title, new.content, new.transcript);
END;
"""


# Versioned migrations applied on top of SCHEMA_SQL (tracked via PRAGMA user_version).
SCHEMA_VERSION = 1
MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT '',
        finished_at TEXT NOT NULL DEFAULT '',
        return_code INTEGER,
        result_json TEXT NOT NULL DEFAULT '{}',
        error TEXT NOT NULL DEFAULT '',
        logs_json TEXT NOT NULL DEFAULT '[]',
        progress_current INTEGER NOT NULL DEFAULT 0,
        progress_total INTEGER NOT NULL DEFAULT 0,
        progress_text TEXT NOT NULL DEFAULT '',
        params_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_started_at ON jobs(started_at DESC);
    CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
    """,
}


def now_iso() -> str:
    """Return local ISO-8601 timestamp with timezone offset."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def compute_message_uid(
    chat_name: str,
    sender: str,
    msg_type: str,
    content: str,
    native_id: str | None = None,
    time_bucket: str | None = None,
) -> str:
    """Build a stable deduplication key for an incoming WeChat message."""
    if native_id:
        raw = f"native:{chat_name}:{native_id}"
    else:
        bucket = time_bucket or datetime.now().strftime("%Y-%m-%d %H:%M")
        raw = f"hash:{chat_name}|{sender}|{msg_type}|{content}|{bucket}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class WorkbenchDB:
    """SQLite storage layer for the local AI workbench."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection configured with WAL mode and foreign keys."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create all tables, indexes, and FTS5 triggers if missing, then apply versioned migrations."""
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._apply_migrations(conn)

    @staticmethod
    def _apply_migrations(conn: sqlite3.Connection) -> None:
        """Bring the database up to SCHEMA_VERSION using PRAGMA user_version (idempotent, forward-only)."""
        current = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        if current >= SCHEMA_VERSION:
            return
        for version in range(current + 1, SCHEMA_VERSION + 1):
            script = MIGRATIONS.get(version)
            if script:
                conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {int(version)};")

    def schema_version(self) -> int:
        with self.connect() as conn:
            return int(conn.execute("PRAGMA user_version;").fetchone()[0])

    # ------------------------------------------------------------------ background jobs

    def save_job(self, job: dict[str, Any]) -> None:
        """Insert or update a persisted background job record."""
        progress = job.get("progress") or {}
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, kind, title, status, started_at, finished_at, return_code,
                    result_json, error, logs_json, progress_current, progress_total,
                    progress_text, params_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    kind=excluded.kind, title=excluded.title, status=excluded.status,
                    started_at=excluded.started_at, finished_at=excluded.finished_at,
                    return_code=excluded.return_code, result_json=excluded.result_json,
                    error=excluded.error, logs_json=excluded.logs_json,
                    progress_current=excluded.progress_current,
                    progress_total=excluded.progress_total,
                    progress_text=excluded.progress_text,
                    params_json=excluded.params_json, updated_at=excluded.updated_at
                """,
                (
                    job["job_id"],
                    job.get("kind", ""),
                    job.get("title", ""),
                    job.get("status", ""),
                    job.get("started_at", ""),
                    job.get("finished_at", ""),
                    job.get("return_code"),
                    json.dumps(job.get("result") or {}, ensure_ascii=False, default=str),
                    job.get("error", ""),
                    json.dumps(list(job.get("logs") or []), ensure_ascii=False),
                    int(progress.get("current") or 0),
                    int(progress.get("total") or 0),
                    str(progress.get("text") or ""),
                    json.dumps(job.get("params") or {}, ensure_ascii=False, default=str),
                    now_iso(),
                ),
            )

    @staticmethod
    def _job_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        def _loads(raw: str, default: Any) -> Any:
            try:
                return json.loads(raw) if raw else default
            except (TypeError, ValueError):
                return default

        return {
            "job_id": row["job_id"],
            "kind": row["kind"],
            "title": row["title"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "return_code": row["return_code"],
            "result": _loads(row["result_json"], {}),
            "error": row["error"],
            "logs": _loads(row["logs_json"], []),
            "progress": {
                "current": row["progress_current"],
                "total": row["progress_total"],
                "text": row["progress_text"],
            },
            "params": _loads(row["params_json"], {}),
            "cancellable": False,
        }

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._job_row_to_dict(row) if row else None

    def list_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY started_at DESC, rowid DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [self._job_row_to_dict(r) for r in rows]

    def mark_interrupted_jobs(self, reason: str = "工作台重启，任务被中断") -> int:
        """Flag jobs left in an active state by a previous process as interrupted."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'interrupted',
                    error = CASE WHEN error = '' THEN ? ELSE error END,
                    finished_at = CASE WHEN finished_at = '' THEN ? ELSE finished_at END,
                    updated_at = ?
                WHERE status IN ('queued', 'running', 'canceling')
                """,
                (reason, now_iso(), now_iso()),
            )
            return int(cur.rowcount or 0)

    def prune_jobs(self, keep: int = 200) -> int:
        """Keep only the newest `keep` finished job records (active ones are never pruned)."""
        keep = max(0, int(keep))
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM jobs
                WHERE status NOT IN ('queued', 'running', 'canceling')
                  AND job_id NOT IN (
                      SELECT job_id FROM jobs ORDER BY started_at DESC, rowid DESC LIMIT ?
                  )
                """,
                (keep,),
            )
            return int(cur.rowcount or 0)

    def insert_wechat_message(
        self,
        *,
        chat_name: str,
        sender: str,
        content: str,
        msg_type: str = "text",
        chat_type: str = "unknown",
        msg_uid: str | None = None,
        received_at: str | None = None,
        raw_payload: dict[str, Any] | None = None,
    ) -> bool:
        """Insert a WeChat message idempotently. Returns True if newly inserted."""
        uid = msg_uid or compute_message_uid(
            chat_name=chat_name,
            sender=sender,
            msg_type=msg_type,
            content=content,
        )
        ts = received_at or now_iso()
        raw_json = json.dumps(raw_payload, ensure_ascii=False) if raw_payload else None

        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO wechat_messages (
                    msg_uid, chat_name, chat_type, sender, msg_type, content, raw_json, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, chat_name, chat_type, sender, msg_type, content, raw_json, ts),
            )
            return cur.rowcount > 0

    def get_pending_wechat_messages(
        self,
        *,
        since_iso: str | None = None,
        until_iso: str | None = None,
        chat_names: list[str] | None = None,
        include_summarized: bool = False,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Fetch WeChat messages (pending only by default, or all in window) ordered chronologically."""
        clauses: list[str] = []
        params: list[Any] = []
        if not include_summarized:
            clauses.append("summarized = 0")
        if since_iso:
            clauses.append("received_at >= ?")
            params.append(since_iso)
        if until_iso:
            clauses.append("received_at < ?")
            params.append(until_iso)
        clean_chats = [c.strip() for c in (chat_names or []) if c.strip()]
        if clean_chats:
            placeholders = ",".join("?" for _ in clean_chats)
            clauses.append(f"chat_name IN ({placeholders})")
            params.extend(clean_chats)
        params.append(limit)

        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        sql = f"SELECT * FROM wechat_messages {where}ORDER BY received_at ASC, id ASC LIMIT ?"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def list_wechat_chat_names(self) -> list[str]:
        """Return distinct chat_name values stored in wechat_messages."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT chat_name FROM wechat_messages ORDER BY chat_name ASC"
            ).fetchall()
            return [str(row["chat_name"]) for row in rows]

    @staticmethod
    def _update_message_status(
        conn: sqlite3.Connection,
        message_ids: list[int],
        *,
        summarized: int,
        digest_id: int | None = None,
    ) -> int:
        if not message_ids:
            return 0
        updated = 0
        chunk_size = 500
        for idx in range(0, len(message_ids), chunk_size):
            batch = message_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in batch)
            cur = conn.execute(
                f"UPDATE wechat_messages SET summarized = ?, digest_id = ? WHERE id IN ({placeholders})",
                [summarized, digest_id, *batch],
            )
            updated += cur.rowcount
        return updated

    def mark_messages_noise(self, message_ids: list[int]) -> int:
        """Mark filtered noise messages as skipped (summarized = 2)."""
        if not message_ids:
            return 0
        with self.connect() as conn:
            return self._update_message_status(conn, message_ids, summarized=2, digest_id=None)

    def save_hourly_digest(
        self,
        *,
        hour_start: str,
        hour_end: str,
        high_priority: list[dict[str, Any]],
        summaries: list[dict[str, Any]],
        message_count: int,
        markdown_path: str = "",
        message_ids: list[int] | None = None,
    ) -> int:
        """Persist an hourly digest and atomically mark included messages as summarized."""
        hp_json = json.dumps(high_priority, ensure_ascii=False)
        sum_json = json.dumps(summaries, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO wechat_hourly_digests (
                    hour_start, hour_end, high_priority_json, summaries_json, message_count, markdown_path
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (hour_start, hour_end) DO UPDATE SET
                    high_priority_json = excluded.high_priority_json,
                    summaries_json = excluded.summaries_json,
                    message_count = excluded.message_count,
                    markdown_path = excluded.markdown_path
                """,
                (hour_start, hour_end, hp_json, sum_json, message_count, markdown_path),
            )
            row = conn.execute(
                "SELECT id FROM wechat_hourly_digests WHERE hour_start = ? AND hour_end = ?",
                (hour_start, hour_end),
            ).fetchone()
            assert row is not None
            digest_id = int(row["id"])
            if message_ids:
                self._update_message_status(
                    conn,
                    message_ids,
                    summarized=1,
                    digest_id=digest_id,
                )
            return digest_id

    def list_recent_digests(self, limit: int = 24) -> list[dict[str, Any]]:
        """List recent hourly WeChat digests ordered newest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM wechat_hourly_digests ORDER BY hour_end DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["high_priority"] = json.loads(item.get("high_priority_json") or "[]")
                item["summaries"] = json.loads(item.get("summaries_json") or "[]")
                results.append(item)
            return results

    def search_wechat_messages(
        self,
        query: str,
        *,
        chat_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Search WeChat messages using FTS5 trigram (>=3 chars) or LIKE (<3 chars)."""
        cleaned = query.strip()
        if not cleaned:
            return []

        with self.connect() as conn:
            if len(cleaned) >= 3:
                fts_phrase = '"' + cleaned.replace('"', '""') + '"'
                params: list[Any] = [fts_phrase]
                extra = ""
                if chat_name:
                    extra = " AND m.chat_name = ?"
                    params.append(chat_name)
                params.append(limit)
                sql = (
                    "SELECT m.* FROM wechat_messages_fts f "
                    "JOIN wechat_messages m ON m.id = f.rowid "
                    f"WHERE wechat_messages_fts MATCH ?{extra} "
                    "ORDER BY m.received_at DESC, m.id DESC LIMIT ?"
                )
                rows = conn.execute(sql, params).fetchall()
            else:
                pattern = f"%{_escape_like(cleaned)}%"
                params = [pattern, pattern, pattern]
                extra = ""
                if chat_name:
                    extra = " AND chat_name = ?"
                    params.append(chat_name)
                params.append(limit)
                sql = (
                    "SELECT * FROM wechat_messages "
                    "WHERE (content LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\' "
                    f"OR chat_name LIKE ? ESCAPE '\\'){extra} "
                    "ORDER BY received_at DESC, id DESC LIMIT ?"
                )
                rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def upsert_creator(
        self,
        *,
        platform: str,
        creator_uid: str,
        name: str,
        profile_url: str = "",
        fetch_mode: str = "mediacrawler",
        enabled: bool = True,
    ) -> int:
        """Insert or update a tracked creator and return its primary key ID."""
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO creators (platform, creator_uid, name, profile_url, fetch_mode, enabled)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (platform, creator_uid) DO UPDATE SET
                    name = CASE WHEN excluded.name != '' THEN excluded.name ELSE creators.name END,
                    profile_url = CASE
                        WHEN excluded.profile_url != '' THEN excluded.profile_url
                        ELSE creators.profile_url
                    END,
                    fetch_mode = excluded.fetch_mode,
                    enabled = excluded.enabled
                """,
                (platform, creator_uid, name, profile_url, fetch_mode, int(enabled)),
            )
            row = conn.execute(
                "SELECT id FROM creators WHERE platform = ? AND creator_uid = ?",
                (platform, creator_uid),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def get_creator(self, creator_id: int) -> dict[str, Any] | None:
        """Fetch a single creator row by primary key."""
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
            return dict(row) if row else None

    def list_creators(
        self,
        *,
        platform: str | None = None,
        fetch_mode: str | None = None,
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List tracked creators with post counts."""
        clauses: list[str] = []
        params: list[Any] = []
        if platform:
            clauses.append("c.platform = ?")
            params.append(platform)
        if fetch_mode:
            clauses.append("c.fetch_mode = ?")
            params.append(fetch_mode)
        if enabled_only:
            clauses.append("c.enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT c.*,
                    (SELECT COUNT(*) FROM creator_posts p WHERE p.creator_id = c.id) AS post_count,
                    (SELECT COUNT(*) FROM creator_profiles cp WHERE cp.creator_id = c.id) AS profile_count
                FROM creators c
                {where}
                ORDER BY c.id ASC
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def upsert_creator_post(
        self,
        *,
        creator_id: int,
        platform: str,
        post_uid: str,
        title: str = "",
        content: str = "",
        transcript: str = "",
        post_url: str = "",
        media_type: str = "article",
        published_at: str = "",
        likes_count: int = 0,
        comments_count: int = 0,
        shares_count: int = 0,
        collects_count: int = 0,
        top_comments: list[dict[str, Any]] | None = None,
        raw_payload: dict[str, Any] | None = None,
    ) -> int:
        """Insert or update a creator post and return its primary key ID."""
        post_url = sanitize_http_url(post_url)
        comments_json = json.dumps(top_comments or [], ensure_ascii=False)
        raw_json = json.dumps(raw_payload, ensure_ascii=False) if raw_payload else None

        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO creator_posts (
                    creator_id, platform, post_uid, title, content, transcript, post_url,
                    media_type, published_at, likes_count, comments_count, shares_count,
                    collects_count, top_comments_json, raw_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (platform, post_uid) DO UPDATE SET
                    creator_id = excluded.creator_id,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE creator_posts.title END,
                    content = CASE WHEN excluded.content != '' THEN excluded.content ELSE creator_posts.content END,
                    transcript = CASE
                        WHEN excluded.transcript != '' THEN excluded.transcript
                        ELSE creator_posts.transcript
                    END,
                    post_url = CASE
                        WHEN excluded.post_url != '' THEN excluded.post_url
                        ELSE creator_posts.post_url
                    END,
                    media_type = excluded.media_type,
                    published_at = CASE
                        WHEN excluded.published_at != '' THEN excluded.published_at
                        ELSE creator_posts.published_at
                    END,
                    likes_count = excluded.likes_count,
                    comments_count = excluded.comments_count,
                    shares_count = excluded.shares_count,
                    collects_count = excluded.collects_count,
                    top_comments_json = CASE
                        WHEN excluded.top_comments_json != '[]' THEN excluded.top_comments_json
                        ELSE creator_posts.top_comments_json
                    END,
                    raw_json = COALESCE(excluded.raw_json, creator_posts.raw_json),
                    fetched_at = excluded.fetched_at
                """,
                (
                    creator_id,
                    platform,
                    post_uid,
                    title,
                    content,
                    transcript,
                    post_url,
                    media_type,
                    published_at,
                    likes_count,
                    comments_count,
                    shares_count,
                    collects_count,
                    comments_json,
                    raw_json,
                    now_iso(),
                ),
            )
            conn.execute(
                "UPDATE creators SET last_fetched_at = ? WHERE id = ?",
                (now_iso(), creator_id),
            )
            row = conn.execute(
                "SELECT id FROM creator_posts WHERE platform = ? AND post_uid = ?",
                (platform, post_uid),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def search_creator_posts(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Search creator posts using FTS5 trigram (>=3 chars) or LIKE (<3 chars)."""
        cleaned = query.strip()
        if not cleaned:
            return []

        with self.connect() as conn:
            if len(cleaned) >= 3:
                fts_phrase = '"' + cleaned.replace('"', '""') + '"'
                params: list[Any] = [fts_phrase]
                extra = ""
                if platform:
                    extra = " AND p.platform = ?"
                    params.append(platform)
                params.append(limit)
                sql = (
                    "SELECT p.*, c.name AS creator_name FROM creator_posts_fts f "
                    "JOIN creator_posts p ON p.id = f.rowid "
                    "JOIN creators c ON c.id = p.creator_id "
                    f"WHERE creator_posts_fts MATCH ?{extra} "
                    "ORDER BY p.published_at DESC, p.id DESC LIMIT ?"
                )
                rows = conn.execute(sql, params).fetchall()
            else:
                pattern = f"%{_escape_like(cleaned)}%"
                params = [pattern, pattern, pattern]
                extra = ""
                if platform:
                    extra = " AND p.platform = ?"
                    params.append(platform)
                params.append(limit)
                sql = (
                    "SELECT p.*, c.name AS creator_name FROM creator_posts p "
                    "JOIN creators c ON c.id = p.creator_id "
                    "WHERE (p.title LIKE ? ESCAPE '\\' OR p.content LIKE ? ESCAPE '\\' "
                    f"OR p.transcript LIKE ? ESCAPE '\\'){extra} "
                    "ORDER BY p.published_at DESC, p.id DESC LIMIT ?"
                )
                rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def get_stats(self) -> dict[str, int]:
        """Return row counts across core workbench tables."""
        tables = (
            "wechat_messages",
            "wechat_hourly_digests",
            "creators",
            "creator_posts",
            "post_analyses",
            "creator_profiles",
        )
        counts: dict[str, int] = {}
        with self.connect() as conn:
            for table in tables:
                row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()
                counts[table] = int(row["cnt"]) if row else 0
            pending = conn.execute(
                "SELECT COUNT(*) AS cnt FROM wechat_messages WHERE summarized = 0"
            ).fetchone()
            counts["wechat_messages_pending"] = int(pending["cnt"]) if pending else 0
        return counts

    def list_recent_wechat_messages(
        self,
        *,
        chat_name: str | None = None,
        since_iso: str | None = None,
        until_iso: str | None = None,
        include_summarized: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List recent WeChat messages ordered newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if not include_summarized:
            clauses.append("summarized = 0")
        if chat_name:
            clauses.append("chat_name = ?")
            params.append(chat_name)
        if since_iso:
            clauses.append("received_at >= ?")
            params.append(since_iso)
        if until_iso:
            clauses.append("received_at < ?")
            params.append(until_iso)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM wechat_messages {where}ORDER BY received_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def list_creator_posts(
        self,
        *,
        creator_id: int | None = None,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List creator posts joined with creator metadata and analysis status."""
        clauses: list[str] = []
        params: list[Any] = []
        if creator_id is not None:
            clauses.append("p.creator_id = ?")
            params.append(creator_id)
        if platform:
            clauses.append("p.platform = ?")
            params.append(platform)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, c.name AS creator_name, c.fetch_mode AS creator_fetch_mode,
                       a.id AS analysis_id, a.title_hook, a.core_thesis,
                       a.narrative_structure, a.emotional_value,
                       a.comment_pain_points_json, a.full_markdown AS analysis_markdown
                FROM creator_posts p
                JOIN creators c ON c.id = p.creator_id
                LEFT JOIN post_analyses a ON a.post_id = p.id
                {where}
                ORDER BY p.published_at DESC, p.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def get_creator_post(self, post_id: int) -> dict[str, Any] | None:
        """Fetch a single creator post with creator metadata and optional analysis."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT p.*, c.name AS creator_name, c.creator_uid,
                       a.id AS analysis_id, a.title_hook, a.core_thesis,
                       a.narrative_structure, a.emotional_value,
                       a.comment_pain_points_json, a.full_markdown AS analysis_markdown
                FROM creator_posts p
                JOIN creators c ON c.id = p.creator_id
                LEFT JOIN post_analyses a ON a.post_id = p.id
                WHERE p.id = ?
                """,
                (post_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_post_transcript(self, post_id: int, transcript: str) -> None:
        """Persist extracted subtitle or ASR transcript onto a creator post."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE creator_posts SET transcript = ? WHERE id = ?",
                (transcript, post_id),
            )

    def get_posts_pending_transcript(
        self,
        *,
        creator_id: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List video posts that have a URL but no transcript yet."""
        clauses = ["p.transcript = ''", "p.post_url != ''", "p.media_type IN ('video', 'short_video')"]
        params: list[Any] = []
        if creator_id is not None:
            clauses.append("p.creator_id = ?")
            params.append(creator_id)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, c.name AS creator_name
                FROM creator_posts p
                JOIN creators c ON c.id = p.creator_id
                WHERE {' AND '.join(clauses)}
                ORDER BY p.published_at DESC, p.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def get_posts_pending_analysis(
        self,
        *,
        creator_id: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List creator posts that do not have a Map-stage post_analyses row yet."""
        clauses = ["a.id IS NULL"]
        params: list[Any] = []
        if creator_id is not None:
            clauses.append("p.creator_id = ?")
            params.append(creator_id)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, c.name AS creator_name
                FROM creator_posts p
                JOIN creators c ON c.id = p.creator_id
                LEFT JOIN post_analyses a ON a.post_id = p.id
                WHERE {' AND '.join(clauses)}
                ORDER BY p.published_at DESC, p.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def save_post_analysis(
        self,
        *,
        post_id: int,
        title_hook: str,
        core_thesis: str,
        narrative_structure: str,
        emotional_value: str,
        comment_pain_points: list[str],
        full_markdown: str,
        model_name: str,
    ) -> int:
        """Insert or update Map-stage single-post analysis."""
        pain_json = json.dumps(comment_pain_points, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO post_analyses (
                    post_id, title_hook, core_thesis, narrative_structure,
                    emotional_value, comment_pain_points_json, full_markdown, model_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (post_id) DO UPDATE SET
                    title_hook = excluded.title_hook,
                    core_thesis = excluded.core_thesis,
                    narrative_structure = excluded.narrative_structure,
                    emotional_value = excluded.emotional_value,
                    comment_pain_points_json = excluded.comment_pain_points_json,
                    full_markdown = excluded.full_markdown,
                    model_name = excluded.model_name
                """,
                (
                    post_id,
                    title_hook,
                    core_thesis,
                    narrative_structure,
                    emotional_value,
                    pain_json,
                    full_markdown,
                    model_name,
                ),
            )
            row = conn.execute(
                "SELECT id FROM post_analyses WHERE post_id = ?",
                (post_id,),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def get_posts_with_analyses(self, creator_id: int, *, limit: int = 30) -> list[dict[str, Any]]:
        """Fetch a creator's recent posts alongside their Map-stage analyses."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*, a.title_hook, a.core_thesis, a.narrative_structure,
                       a.emotional_value, a.comment_pain_points_json, a.full_markdown AS analysis_markdown
                FROM creator_posts p
                LEFT JOIN post_analyses a ON a.post_id = p.id
                WHERE p.creator_id = ?
                ORDER BY p.published_at DESC, p.id DESC
                LIMIT ?
                """,
                (creator_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def save_creator_profile(
        self,
        *,
        creator_id: int,
        window_post_count: int,
        topic_distribution: dict[str, Any],
        posting_cadence: str,
        hit_vs_flop_insights: str,
        full_markdown: str,
        model_name: str,
    ) -> int:
        """Persist a Reduce-stage longitudinal creator profile report."""
        dist_json = json.dumps(topic_distribution, ensure_ascii=False)
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO creator_profiles (
                    creator_id, window_post_count, topic_distribution_json,
                    posting_cadence, hit_vs_flop_insights, full_markdown, model_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    creator_id,
                    window_post_count,
                    dist_json,
                    posting_cadence,
                    hit_vs_flop_insights,
                    full_markdown,
                    model_name,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_creator_profiles(
        self,
        *,
        creator_id: int | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """List longitudinal creator profiles ordered newest first."""
        params: list[Any] = []
        where = ""
        if creator_id is not None:
            where = "WHERE cp.creator_id = ?"
            params.append(creator_id)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT cp.*, c.name AS creator_name, c.platform AS platform
                FROM creator_profiles cp
                JOIN creators c ON c.id = cp.creator_id
                {where}
                ORDER BY cp.created_at DESC, cp.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["topic_distribution"] = json.loads(item.get("topic_distribution_json") or "{}")
                results.append(item)
            return results
