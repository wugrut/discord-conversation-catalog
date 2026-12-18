"""SQLite + FTS5 database layer for the Discord Conversation Catalog."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    is_bot INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    first_seen TEXT,
    last_seen TEXT,
    message_count INTEGER NOT NULL DEFAULT 0,
    conversation_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conversations (
    channel_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    channel_type TEXT NOT NULL DEFAULT 'UNKNOWN',
    guild_name TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    source_format TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    starred INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    first_message_at TEXT,
    last_message_at TEXT
);

CREATE TABLE IF NOT EXISTS conversation_participants (
    channel_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT,
    last_seen TEXT,
    PRIMARY KEY (channel_id, user_id),
    FOREIGN KEY (channel_id) REFERENCES conversations(channel_id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    attachments TEXT NOT NULL DEFAULT '[]',
    mentions TEXT NOT NULL DEFAULT '[]',
    is_pinned INTEGER NOT NULL DEFAULT 0,
    source_file TEXT NOT NULL DEFAULT '',
    UNIQUE (channel_id, message_id),
    FOREIGN KEY (channel_id) REFERENCES conversations(channel_id) ON DELETE CASCADE,
    FOREIGN KEY (author_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_channel_ts ON messages(channel_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_author_ts ON messages(author_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(timestamp);
CREATE INDEX IF NOT EXISTS idx_participants_user ON conversation_participants(user_id);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    author_name,
    content='messages',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content, author_name)
    VALUES (new.id, new.content, new.author_name);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, author_name)
    VALUES ('delete', old.id, old.content, old.author_name);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, author_name)
    VALUES ('delete', old.id, old.content, old.author_name);
    INSERT INTO messages_fts(rowid, content, author_name)
    VALUES (new.id, new.content, new.author_name);
END;

CREATE TABLE IF NOT EXISTS scan_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    last_scanned_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'never',
    last_summary TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS scan_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    files_scanned INTEGER NOT NULL DEFAULT 0,
    conversations_found INTEGER NOT NULL DEFAULT 0,
    messages_added INTEGER NOT NULL DEFAULT 0,
    messages_skipped INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT ''
);
"""


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _sanitize_fts_query(query: str) -> str:
    """Convert arbitrary user text into a safe FTS5 match expression."""
    tokens = [tok.strip() for tok in query.split() if tok.strip()]
    if not tokens:
        return ""
    escaped = []
    for tok in tokens:
        clean = tok.replace('"', '""')
        if clean.endswith("*") and len(clean) > 1:
            escaped.append(f'"{clean[:-1]}"*')
        else:
            escaped.append(f'"{clean}"*')
    return " AND ".join(escaped)


class CatalogDatabase:
    """Thread-safe SQLite database manager for cataloged Discord conversations."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_conn(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.write_conn() as conn:
            conn.executescript(SCHEMA_SQL)

    # ------------------------------------------------------------------
    # Ingestion helpers
    # ------------------------------------------------------------------

    def upsert_user(
        self,
        conn: sqlite3.Connection,
        user_id: str,
        username: str,
        display_name: str = "",
        is_bot: bool = False,
    ) -> None:
        uid = str(user_id).strip() or f"name:{username.strip().lower()}"
        uname = username.strip() or uid
        dname = display_name.strip() or uname
        conn.execute(
            """
            INSERT INTO users (user_id, username, display_name, is_bot)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = CASE WHEN excluded.username != '' AND excluded.username != excluded.user_id THEN excluded.username ELSE users.username END,
                display_name = CASE WHEN excluded.display_name != '' AND excluded.display_name != excluded.user_id THEN excluded.display_name ELSE users.display_name END,
                is_bot = MAX(users.is_bot, excluded.is_bot)
            """,
            (uid, uname, dname, 1 if is_bot else 0),
        )

    def upsert_conversation(
        self,
        conn: sqlite3.Connection,
        channel_id: str,
        name: str,
        channel_type: str = "UNKNOWN",
        guild_name: str = "",
        source_path: str = "",
        source_format: str = "",
    ) -> None:
        cid = str(channel_id).strip()
        cname = name.strip() or f"Channel {cid}"
        conn.execute(
            """
            INSERT INTO conversations (channel_id, name, channel_type, guild_name, source_path, source_format)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                name = CASE WHEN excluded.name != '' AND excluded.name != ('Channel ' || excluded.channel_id) THEN excluded.name ELSE conversations.name END,
                channel_type = CASE WHEN excluded.channel_type != 'UNKNOWN' THEN excluded.channel_type ELSE conversations.channel_type END,
                guild_name = CASE WHEN excluded.guild_name != '' THEN excluded.guild_name ELSE conversations.guild_name END,
                source_path = CASE WHEN excluded.source_path != '' THEN excluded.source_path ELSE conversations.source_path END,
                source_format = CASE WHEN excluded.source_format != '' THEN excluded.source_format ELSE conversations.source_format END
            """,
            (cid, cname, channel_type, guild_name, source_path, source_format),
        )

    def insert_messages_batch(
        self,
        conn: sqlite3.Connection,
        rows: list[tuple[str, str, str, str, str, str, str, str, int, str]],
    ) -> tuple[int, int]:
        """Insert a batch of messages. Returns (added_count, skipped_count)."""
        if not rows:
            return 0, 0
        before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        conn.executemany(
            """
            INSERT OR IGNORE INTO messages (
                message_id, channel_id, author_id, author_name, timestamp,
                content, attachments, mentions, is_pinned, source_file
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        after = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        added = after - before
        skipped = len(rows) - added
        return added, skipped

    def rebuild_aggregates(self, conn: sqlite3.Connection | None = None) -> None:
        """Recompute denormalized counts and date ranges for users and conversations."""
        if conn is None:
            with self.write_conn() as own_conn:
                self.rebuild_aggregates(own_conn)
            return

        conn.execute("DELETE FROM conversation_participants")
        conn.execute(
            """
            INSERT INTO conversation_participants (channel_id, user_id, message_count, first_seen, last_seen)
            SELECT channel_id, author_id, COUNT(*), MIN(timestamp), MAX(timestamp)
            FROM messages
            GROUP BY channel_id, author_id
            """
        )

        conn.execute(
            """
            UPDATE conversations SET
                message_count = COALESCE((SELECT COUNT(*) FROM messages m WHERE m.channel_id = conversations.channel_id), 0),
                first_message_at = (SELECT MIN(timestamp) FROM messages m WHERE m.channel_id = conversations.channel_id),
                last_message_at = (SELECT MAX(timestamp) FROM messages m WHERE m.channel_id = conversations.channel_id)
            """
        )

        conn.execute(
            """
            UPDATE users SET
                message_count = COALESCE((SELECT COUNT(*) FROM messages m WHERE m.author_id = users.user_id), 0),
                conversation_count = COALESCE((SELECT COUNT(DISTINCT channel_id) FROM conversation_participants p WHERE p.user_id = users.user_id), 0),
                first_seen = (SELECT MIN(timestamp) FROM messages m WHERE m.author_id = users.user_id),
                last_seen = (SELECT MAX(timestamp) FROM messages m WHERE m.author_id = users.user_id)
            """
        )

    # ------------------------------------------------------------------
    # Scan sources & history
    # ------------------------------------------------------------------

    def list_scan_sources(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM scan_sources ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def add_scan_source(self, path: str, label: str = "") -> dict[str, Any]:
        clean_path = str(Path(path).expanduser())
        with self.write_conn() as conn:
            conn.execute(
                """
                INSERT INTO scan_sources (path, label, added_at)
                VALUES (?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    label = CASE WHEN excluded.label != '' THEN excluded.label ELSE scan_sources.label END
                """,
                (clean_path, label.strip() or Path(clean_path).name, utc_now_iso()),
            )
            row = conn.execute("SELECT * FROM scan_sources WHERE path = ?", (clean_path,)).fetchone()
            return dict(row)

    def delete_scan_source(self, source_id: int) -> bool:
        with self.write_conn() as conn:
            cur = conn.execute("DELETE FROM scan_sources WHERE id = ?", (source_id,))
            return cur.rowcount > 0

    def record_scan_start(self, source_path: str) -> int:
        with self.write_conn() as conn:
            cur = conn.execute(
                "INSERT INTO scan_history (source_path, started_at, status) VALUES (?, ?, 'running')",
                (source_path, utc_now_iso()),
            )
            return int(cur.lastrowid)

    def record_scan_finish(
        self,
        history_id: int,
        source_path: str,
        status: str,
        files_scanned: int,
        conversations_found: int,
        messages_added: int,
        messages_skipped: int,
        error_message: str = "",
    ) -> None:
        now = utc_now_iso()
        summary = (
            f"{files_scanned} files, {conversations_found} conversations, "
            f"+{messages_added} new ({messages_skipped} duplicate)"
        )
        if error_message:
            summary = f"Error: {error_message}"
        with self.write_conn() as conn:
            conn.execute(
                """
                UPDATE scan_history
                SET finished_at = ?, status = ?, files_scanned = ?,
                    conversations_found = ?, messages_added = ?,
                    messages_skipped = ?, error_message = ?
                WHERE id = ?
                """,
                (
                    now,
                    status,
                    files_scanned,
                    conversations_found,
                    messages_added,
                    messages_skipped,
                    error_message,
                    history_id,
                ),
            )
            conn.execute(
                """
                UPDATE scan_sources
                SET last_scanned_at = ?, last_status = ?, last_summary = ?
                WHERE path = ?
                """,
                (now, status, summary, source_path),
            )

    def list_scan_history(self, limit: int = 25) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM scan_history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Dashboard & Query API
    # ------------------------------------------------------------------

    def get_overview(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            totals = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM users WHERE message_count > 0) AS total_users,
                    (SELECT COUNT(*) FROM conversations WHERE message_count > 0) AS total_conversations,
                    (SELECT COUNT(*) FROM messages) AS total_messages,
                    (SELECT COUNT(*) FROM conversations WHERE starred = 1) AS starred_conversations,
                    (SELECT MIN(timestamp) FROM messages) AS earliest_message,
                    (SELECT MAX(timestamp) FROM messages) AS latest_message
                """
            ).fetchone()

            top_users = conn.execute(
                """
                SELECT user_id, username, display_name, is_bot, message_count, conversation_count, last_seen, tags
                FROM users
                WHERE message_count > 0
                ORDER BY message_count DESC
                LIMIT 10
                """
            ).fetchall()

            recent_conversations = conn.execute(
                """
                SELECT channel_id, name, channel_type, guild_name, category, tags, starred, message_count, last_message_at
                FROM conversations
                WHERE message_count > 0
                ORDER BY last_message_at DESC
                LIMIT 10
                """
            ).fetchall()

            categories = conn.execute(
                """
                SELECT COALESCE(NULLIF(category, ''), 'Uncategorized') AS category, COUNT(*) AS count
                FROM conversations
                WHERE message_count > 0
                GROUP BY COALESCE(NULLIF(category, ''), 'Uncategorized')
                ORDER BY count DESC
                """
            ).fetchall()

            return {
                "totals": dict(totals),
                "top_users": [
                    {**dict(u), "tags": _parse_json_list(u["tags"])} for u in top_users
                ],
                "recent_conversations": [
                    {**dict(c), "tags": _parse_json_list(c["tags"]), "starred": bool(c["starred"])}
                    for c in recent_conversations
                ],
                "categories": [dict(c) for c in categories],
            }

    def list_users(
        self,
        search: str = "",
        tag: str = "",
        sort: str = "messages",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        where = ["message_count > 0"]
        params: list[Any] = []
        if search:
            like = f"%{search}%"
            where.append("(username LIKE ? OR display_name LIKE ? OR user_id LIKE ? OR notes LIKE ?)")
            params.extend([like, like, like, like])
        if tag:
            where.append("tags LIKE ?")
            params.append(f'%"{tag}"%')

        order_map = {
            "messages": "message_count DESC, username ASC",
            "conversations": "conversation_count DESC, message_count DESC",
            "recent": "last_seen DESC, message_count DESC",
            "name": "LOWER(display_name) ASC, LOWER(username) ASC",
        }
        order_by = order_map.get(sort, order_map["messages"])
        where_sql = " AND ".join(where)

        with self.read_conn() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM users WHERE {where_sql}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM users
                WHERE {where_sql}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            items = [
                {**dict(r), "is_bot": bool(r["is_bot"]), "tags": _parse_json_list(r["tags"])}
                for r in rows
            ]
            return {"total": total, "items": items}

    def get_user_detail(self, user_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not user:
                return None
            convos = conn.execute(
                """
                SELECT
                    c.channel_id, c.name, c.channel_type, c.guild_name, c.category,
                    c.tags, c.starred, c.message_count AS total_messages,
                    p.message_count AS user_messages, p.first_seen, p.last_seen
                FROM conversation_participants p
                JOIN conversations c ON c.channel_id = p.channel_id
                WHERE p.user_id = ?
                ORDER BY p.last_seen DESC
                """,
                (user_id,),
            ).fetchall()
            recent_msgs = conn.execute(
                """
                SELECT m.id, m.message_id, m.channel_id, c.name AS channel_name, c.guild_name,
                       m.timestamp, m.content, m.attachments
                FROM messages m
                JOIN conversations c ON c.channel_id = m.channel_id
                WHERE m.author_id = ?
                ORDER BY m.timestamp DESC
                LIMIT 50
                """,
                (user_id,),
            ).fetchall()
            return {
                "user": {
                    **dict(user),
                    "is_bot": bool(user["is_bot"]),
                    "tags": _parse_json_list(user["tags"]),
                },
                "conversations": [
                    {**dict(c), "tags": _parse_json_list(c["tags"]), "starred": bool(c["starred"])}
                    for c in convos
                ],
                "recent_messages": [
                    {**dict(m), "attachments": _parse_json_list(m["attachments"])}
                    for m in recent_msgs
                ],
            }

    def update_user_metadata(
        self, user_id: str, notes: str | None = None, tags: list[str] | None = None
    ) -> dict[str, Any] | None:
        with self.write_conn() as conn:
            existing = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not existing:
                return None
            new_notes = existing["notes"] if notes is None else notes
            new_tags = (
                existing["tags"]
                if tags is None
                else json.dumps(sorted({t.strip() for t in tags if t.strip()}))
            )
            conn.execute(
                "UPDATE users SET notes = ?, tags = ? WHERE user_id = ?",
                (new_notes, new_tags, user_id),
            )
            updated = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return {
                **dict(updated),
                "is_bot": bool(updated["is_bot"]),
                "tags": _parse_json_list(updated["tags"]),
            }

    def list_conversations(
        self,
        search: str = "",
        user_id: str = "",
        channel_type: str = "",
        category: str = "",
        tag: str = "",
        starred_only: bool = False,
        sort: str = "recent",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        where = ["c.message_count > 0"]
        params: list[Any] = []
        joins = ""

        if user_id:
            joins = "JOIN conversation_participants p ON p.channel_id = c.channel_id"
            where.append("p.user_id = ?")
            params.append(user_id)
        if search:
            like = f"%{search}%"
            where.append("(c.name LIKE ? OR c.guild_name LIKE ? OR c.notes LIKE ? OR c.category LIKE ?)")
            params.extend([like, like, like, like])
        if channel_type:
            where.append("c.channel_type = ?")
            params.append(channel_type)
        if category:
            if category == "Uncategorized":
                where.append("c.category = ''")
            else:
                where.append("c.category = ?")
                params.append(category)
        if tag:
            where.append("c.tags LIKE ?")
            params.append(f'%"{tag}"%')
        if starred_only:
            where.append("c.starred = 1")

        order_map = {
            "recent": "c.last_message_at DESC",
            "messages": "c.message_count DESC",
            "name": "LOWER(c.name) ASC",
            "oldest": "c.first_message_at ASC",
        }
        order_by = order_map.get(sort, order_map["recent"])
        where_sql = " AND ".join(where)

        with self.read_conn() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM conversations c {joins} WHERE {where_sql}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT c.*
                FROM conversations c
                {joins}
                WHERE {where_sql}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            items = []
            for r in rows:
                part_rows = conn.execute(
                    """
                    SELECT u.user_id, u.username, u.display_name, p.message_count
                    FROM conversation_participants p
                    JOIN users u ON u.user_id = p.user_id
                    WHERE p.channel_id = ?
                    ORDER BY p.message_count DESC
                    LIMIT 6
                    """,
                    (r["channel_id"],),
                ).fetchall()
                items.append(
                    {
                        **dict(r),
                        "tags": _parse_json_list(r["tags"]),
                        "starred": bool(r["starred"]),
                        "participants": [dict(pr) for pr in part_rows],
                    }
                )
            return {"total": total, "items": items}

    def get_conversation_detail(
        self,
        channel_id: str,
        author_id: str = "",
        q: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            convo = conn.execute(
                "SELECT * FROM conversations WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if not convo:
                return None

            participants = conn.execute(
                """
                SELECT u.user_id, u.username, u.display_name, u.is_bot,
                       p.message_count, p.first_seen, p.last_seen
                FROM conversation_participants p
                JOIN users u ON u.user_id = p.user_id
                WHERE p.channel_id = ?
                ORDER BY p.message_count DESC
                """,
                (channel_id,),
            ).fetchall()

            where = ["m.channel_id = ?"]
            params: list[Any] = [channel_id]
            if author_id:
                where.append("m.author_id = ?")
                params.append(author_id)
            if q:
                where.append("(m.content LIKE ? OR m.author_name LIKE ?)")
                params.extend([f"%{q}%", f"%{q}%"])

            where_sql = " AND ".join(where)
            total_messages = conn.execute(
                f"SELECT COUNT(*) FROM messages m WHERE {where_sql}", params
            ).fetchone()[0]
            msgs = conn.execute(
                f"""
                SELECT m.id, m.message_id, m.channel_id, m.author_id, m.author_name,
                       m.timestamp, m.content, m.attachments, m.mentions, m.is_pinned
                FROM messages m
                WHERE {where_sql}
                ORDER BY m.timestamp ASC, m.id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            return {
                "conversation": {
                    **dict(convo),
                    "tags": _parse_json_list(convo["tags"]),
                    "starred": bool(convo["starred"]),
                },
                "participants": [
                    {**dict(p), "is_bot": bool(p["is_bot"])} for p in participants
                ],
                "total_messages": total_messages,
                "messages": [
                    {
                        **dict(m),
                        "attachments": _parse_json_list(m["attachments"]),
                        "mentions": _parse_json_list(m["mentions"]),
                        "is_pinned": bool(m["is_pinned"]),
                    }
                    for m in msgs
                ],
            }

    def update_conversation_metadata(
        self,
        channel_id: str,
        category: str | None = None,
        tags: list[str] | None = None,
        notes: str | None = None,
        starred: bool | None = None,
    ) -> dict[str, Any] | None:
        with self.write_conn() as conn:
            existing = conn.execute(
                "SELECT * FROM conversations WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if not existing:
                return None
            new_category = existing["category"] if category is None else category.strip()
            new_notes = existing["notes"] if notes is None else notes
            new_starred = existing["starred"] if starred is None else (1 if starred else 0)
            new_tags = (
                existing["tags"]
                if tags is None
                else json.dumps(sorted({t.strip() for t in tags if t.strip()}))
            )
            conn.execute(
                """
                UPDATE conversations
                SET category = ?, tags = ?, notes = ?, starred = ?
                WHERE channel_id = ?
                """,
                (new_category, new_tags, new_notes, new_starred, channel_id),
            )
            updated = conn.execute(
                "SELECT * FROM conversations WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            return {
                **dict(updated),
                "tags": _parse_json_list(updated["tags"]),
                "starred": bool(updated["starred"]),
            }

    def search_messages(
        self,
        query: str,
        user_id: str = "",
        channel_id: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        fts_query = _sanitize_fts_query(query)
        if not fts_query:
            return {"total": 0, "items": []}

        where = ["messages_fts MATCH ?"]
        params: list[Any] = [fts_query]
        if user_id:
            where.append("m.author_id = ?")
            params.append(user_id)
        if channel_id:
            where.append("m.channel_id = ?")
            params.append(channel_id)
        if date_from:
            where.append("m.timestamp >= ?")
            params.append(date_from)
        if date_to:
            where.append("m.timestamp <= ?")
            params.append(date_to + "T23:59:59Z" if len(date_to) == 10 else date_to)

        where_sql = " AND ".join(where)

        with self.read_conn() as conn:
            total = conn.execute(
                f"""
                SELECT COUNT(*)
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                WHERE {where_sql}
                """,
                params,
            ).fetchone()[0]

            rows = conn.execute(
                f"""
                SELECT
                    m.id, m.message_id, m.channel_id, c.name AS channel_name,
                    c.guild_name, c.channel_type, m.author_id, m.author_name,
                    m.timestamp, m.content, m.attachments,
                    snippet(messages_fts, 0, '<mark>', '</mark>', '...', 24) AS snippet
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                JOIN conversations c ON c.channel_id = m.channel_id
                WHERE {where_sql}
                ORDER BY m.timestamp DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            return {
                "total": total,
                "items": [
                    {**dict(r), "attachments": _parse_json_list(r["attachments"])}
                    for r in rows
                ],
            }

    def export_conversation_rows(self, channel_id: str) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT m.message_id, m.timestamp, m.author_id, m.author_name,
                       m.content, m.attachments, m.is_pinned
                FROM messages m
                WHERE m.channel_id = ?
                ORDER BY m.timestamp ASC, m.id ASC
                """,
                (channel_id,),
            ).fetchall()
            return [
                {
                    **dict(r),
                    "attachments": _parse_json_list(r["attachments"]),
                    "is_pinned": bool(r["is_pinned"]),
                }
                for r in rows
            ]
