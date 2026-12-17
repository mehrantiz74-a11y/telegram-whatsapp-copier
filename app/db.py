"""SQLite WAL store: routes, durable jobs, history, sessions, settings.

Writers take one lock and an IMMEDIATE transaction. A job is durable once
``ingest`` commits. Crash recovery resets ``sending`` back to ``queued``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from app.domain import (
    KIND_ERRORS,
    PRIORITY_BACKFILL,
    PRIORITY_LIVE,
    PROTECTED_ERROR,
    SUPPORTED_KINDS,
    TOO_LARGE_ERROR,
    NormalizedPost,
    Part,
    clean_copied_text,
    is_new_telegram,
    is_new_whatsapp,
    parse_cleanup_patterns,
    plan_failure,
    redact,
    source_usernames_for_cleanup,
)
from app.security import hash_password

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    success INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_ip ON login_attempts(ip, created_at);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT,
    username TEXT,
    role TEXT NOT NULL DEFAULT 'unknown',
    role_locked INTEGER NOT NULL DEFAULT 0,
    membership TEXT,
    can_read INTEGER NOT NULL DEFAULT 0,
    can_post INTEGER NOT NULL DEFAULT 0,
    protected INTEGER NOT NULL DEFAULT 0,
    cursor_ready INTEGER NOT NULL DEFAULT 0,
    last_seen_id TEXT,
    last_seen_ts REAL,
    seen_ids_json TEXT NOT NULL DEFAULT '[]',
    meta_json TEXT,
    discovered_at REAL,
    updated_at REAL,
    UNIQUE(platform, external_id)
);
CREATE TABLE IF NOT EXISTS routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    source_channel_id INTEGER NOT NULL REFERENCES channels(id),
    dest_channel_id INTEGER NOT NULL REFERENCES channels(id),
    backfill_count INTEGER NOT NULL DEFAULT 0,
    backfill_status TEXT NOT NULL DEFAULT 'none',
    backfill_fetched INTEGER,
    backfill_note TEXT,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    cleanup_enabled INTEGER NOT NULL DEFAULT 1,
    cleanup_patterns TEXT NOT NULL DEFAULT '',
    cleanup_replacement TEXT NOT NULL DEFAULT '',
    cleanup_cut_from TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_routes_source ON routes(source_channel_id, deleted);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id INTEGER NOT NULL REFERENCES routes(id),
    priority INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    source_message_id TEXT NOT NULL,
    part_index INTEGER NOT NULL,
    group_id TEXT,
    kind TEXT NOT NULL,
    origin TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    last_error TEXT,
    dest_message_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(route_id, source_message_id, part_index)
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(route_id, priority, status, seq);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    route_id INTEGER,
    source_message_id TEXT,
    part_index INTEGER,
    kind TEXT,
    status TEXT NOT NULL,
    error TEXT,
    dest_message_id TEXT,
    attempt INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_route ON history(route_id, id DESC);
CREATE TABLE IF NOT EXISTS health_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    component TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rr_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_route_id INTEGER
);
"""


def _row(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


class Repository:
    def __init__(self, path: Path, now_fn: Callable[[], float] | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now_fn or time.time
        self._lock = threading.Lock()
        self._health_seen: dict[tuple[str, str, str], list[float]] = {}
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        _ensure_route_cleanup_columns(self._conn)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def now(self) -> float:
        return float(self._now())

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def backup_to(self, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = sqlite3.connect(dest)
        try:
            with self._lock:
                self._conn.backup(out)
        finally:
            out.close()
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass

    # --- settings / password -------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def all_settings(self) -> dict[str, str]:
        with self._tx() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def has_password(self) -> bool:
        return bool(self.get_setting("panel_password_hash"))

    def set_password(self, password: str) -> None:
        self.set_setting("panel_password_hash", hash_password(password))

    def password_hash(self) -> str | None:
        return self.get_setting("panel_password_hash")

    # --- sessions ------------------------------------------------------------

    def create_session(self, token_hash: str, csrf: str, expires_at: float) -> None:
        now = self.now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO sessions(token_hash, csrf, created_at, expires_at) VALUES(?,?,?,?)",
                (token_hash, csrf, now, expires_at),
            )

    def get_session(self, token_hash: str) -> dict | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
        session = _row(row)
        if session and session["expires_at"] < self.now():
            self.delete_session(token_hash)
            return None
        return session

    def touch_session(self, token_hash: str, expires_at: float) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE sessions SET expires_at=? WHERE token_hash=?", (expires_at, token_hash))

    def delete_session(self, token_hash: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    def record_login(self, ip: str, success: bool) -> None:
        now = self.now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO login_attempts(ip, success, created_at) VALUES(?,?,?)",
                (ip, 1 if success else 0, now),
            )
            conn.execute("DELETE FROM login_attempts WHERE created_at < ?", (now - 2 * 86400,))
            if success:
                conn.execute("DELETE FROM login_attempts WHERE ip=? AND success=0", (ip,))

    def recent_failures(self, ip: str, since: float) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM login_attempts WHERE ip=? AND success=0 AND created_at>=?",
                (ip, since),
            ).fetchone()
        return int(row["n"])

    # --- channels / routes ---------------------------------------------------

    def upsert_channel(self, data: dict) -> int:
        now = self.now()
        platform = data["platform"]
        external_id = str(data["external_id"])
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM channels WHERE platform=? AND external_id=?",
                (platform, external_id),
            ).fetchone()
            if existing is None:
                role = data.get("role") or "unknown"
                cur = conn.execute(
                    """INSERT INTO channels(
                        platform, external_id, title, username, role, role_locked, membership,
                        can_read, can_post, protected, meta_json, discovered_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        platform,
                        external_id,
                        data.get("title"),
                        data.get("username"),
                        role,
                        1 if data.get("role_locked") else 0,
                        data.get("membership"),
                        1 if data.get("can_read") else 0,
                        1 if data.get("can_post") else 0,
                        1 if data.get("protected") else 0,
                        json.dumps(data.get("meta") or {}, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid)
            role = existing["role"]
            locked = existing["role_locked"]
            suggestion = data.get("role")
            if not locked and suggestion and suggestion != "unknown":
                if role == "unknown" or suggestion != role:
                    role = suggestion
            conn.execute(
                """UPDATE channels SET title=?, username=?, role=?, membership=?,
                   can_read=?, can_post=?, protected=?, meta_json=?, updated_at=? WHERE id=?""",
                (
                    data.get("title") if data.get("title") is not None else existing["title"],
                    data.get("username") if "username" in data else existing["username"],
                    role,
                    data.get("membership") if data.get("membership") is not None else existing["membership"],
                    1 if data.get("can_read", existing["can_read"]) else 0,
                    1 if data.get("can_post", existing["can_post"]) else 0,
                    1 if data.get("protected", existing["protected"]) else 0,
                    json.dumps(data.get("meta") or {}, ensure_ascii=False) if data.get("meta") is not None else existing["meta_json"],
                    now,
                    existing["id"],
                ),
            )
            return int(existing["id"])

    def set_channel_role(self, channel_id: int, role: str) -> None:
        if role not in {"source", "destination", "both", "unknown"}:
            raise ValueError("نقش کانال نامعتبر است")
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE channels SET role=?, role_locked=1, updated_at=? WHERE id=?",
                (role, self.now(), channel_id),
            )
            if cur.rowcount != 1:
                raise ValueError("کانال پیدا نشد")

    def list_channels(self) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM channels ORDER BY platform, title, id").fetchall()
        return [dict(row) for row in rows]

    def get_channel(self, channel_id: int) -> dict | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
        return _row(row)

    def get_channel_by_external(self, platform: str, external_id: str) -> dict | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM channels WHERE platform=? AND external_id=?",
                (platform, str(external_id)),
            ).fetchone()
        return _row(row)

    def remember_channel_external_id(
        self,
        channel_id: int,
        new_external_id: str,
        *,
        username: str | None = None,
        title: str | None = None,
    ) -> None:
        """Persist a resolved locator (peer id or @newsletter JID) on the same row.

        Routes keep their foreign key to ``channels.id``. If another row already
        has this locator, this call leaves the row unchanged so uniqueness holds.
        """

        new_external_id = str(new_external_id)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
            if row is None:
                raise ValueError("کانال پیدا نشد")
            if row["external_id"] == new_external_id:
                conn.execute(
                    """UPDATE channels SET username=COALESCE(?, username),
                       title=COALESCE(?, title), updated_at=? WHERE id=?""",
                    (username, title, self.now(), channel_id),
                )
                return
            conflict = conn.execute(
                "SELECT id FROM channels WHERE platform=? AND external_id=? AND id!=?",
                (row["platform"], new_external_id, channel_id),
            ).fetchone()
            if conflict is not None:
                return
            conn.execute(
                """UPDATE channels SET external_id=?, username=COALESCE(?, username),
                   title=COALESCE(?, title), updated_at=? WHERE id=?""",
                (new_external_id, username, title, self.now(), channel_id),
            )

    def set_cursor_if_empty(self, channel_id: int, message_id: str, ts: float) -> bool:
        seen = json.dumps([message_id] if message_id else [])
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE channels SET cursor_ready=1, last_seen_id=?, last_seen_ts=?, seen_ids_json=?, updated_at=?
                   WHERE id=? AND cursor_ready=0""",
                (str(message_id), float(ts), seen, self.now(), channel_id),
            )
            return cur.rowcount == 1

    def create_route(
        self,
        name: str,
        source_id: int,
        dest_id: int,
        backfill_count: int,
        enabled: bool = True,
        *,
        cleanup_enabled: bool = True,
        cleanup_patterns: str = "",
        cleanup_replacement: str = "",
        cleanup_cut_from: str = "",
    ) -> int:
        if backfill_count not in {0, 10, 20}:
            raise ValueError("بک‌فیل فقط ۰، ۱۰ یا ۲۰ است")
        patterns = _validated_cleanup_patterns(cleanup_patterns)
        replacement = _validated_cleanup_replacement(cleanup_replacement)
        cut_from = _validated_cleanup_cut_from(cleanup_cut_from)
        now = self.now()
        with self._tx() as conn:
            source = conn.execute("SELECT * FROM channels WHERE id=?", (source_id,)).fetchone()
            dest = conn.execute("SELECT * FROM channels WHERE id=?", (dest_id,)).fetchone()
            if source is None or dest is None:
                raise ValueError("کانال مبدأ یا مقصد پیدا نشد")
            if dest["platform"] != "whatsapp":
                raise ValueError("مقصد باید کانال واتساپ باشد")
            if source["platform"] == dest["platform"] and source["external_id"] == dest["external_id"]:
                raise ValueError("مبدأ و مقصد نمی‌توانند یکی باشند")
            status = "pending" if backfill_count else "none"
            cur = conn.execute(
                "INSERT INTO routes("
                "name, enabled, source_channel_id, dest_channel_id, backfill_count, "
                "backfill_status, created_at, updated_at, "
                "cleanup_enabled, cleanup_patterns, cleanup_replacement, cleanup_cut_from"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    name.strip() or "مسیر",
                    1 if enabled else 0,
                    source_id,
                    dest_id,
                    backfill_count,
                    status,
                    now,
                    now,
                    1 if cleanup_enabled else 0,
                    patterns,
                    replacement,
                    cut_from,
                ),
            )
            return int(cur.lastrowid)

    def update_route_cleanup(
        self,
        route_id: int,
        *,
        cleanup_enabled: bool,
        cleanup_patterns: str = "",
        cleanup_replacement: str = "",
        cleanup_cut_from: str = "",
    ) -> None:
        patterns = _validated_cleanup_patterns(cleanup_patterns)
        replacement = _validated_cleanup_replacement(cleanup_replacement)
        cut_from = _validated_cleanup_cut_from(cleanup_cut_from)
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE routes SET cleanup_enabled=?, cleanup_patterns=?, cleanup_replacement=?, "
                "cleanup_cut_from=?, updated_at=? "
                "WHERE id=? AND deleted=0",
                (1 if cleanup_enabled else 0, patterns, replacement, cut_from, self.now(), route_id),
            )
            if cur.rowcount != 1:
                raise ValueError("مسیر پیدا نشد")

    def update_route_destination(self, route_id: int, dest_id: int) -> None:
        with self._tx() as conn:
            dest = conn.execute("SELECT * FROM channels WHERE id=?", (dest_id,)).fetchone()
            if dest is None:
                raise ValueError("کانال مقصد پیدا نشد")
            if dest["platform"] != "whatsapp":
                raise ValueError("مقصد باید کانال واتساپ باشد")
            route = conn.execute("SELECT * FROM routes WHERE id=? AND deleted=0", (route_id,)).fetchone()
            if route is None:
                raise ValueError("مسیر پیدا نشد")
            source = conn.execute(
                "SELECT * FROM channels WHERE id=?", (route["source_channel_id"],)
            ).fetchone()
            if source is None:
                raise ValueError("کانال مبدأ پیدا نشد")
            if source["platform"] == dest["platform"] and source["external_id"] == dest["external_id"]:
                raise ValueError("مبدأ و مقصد نمی‌توانند یکی باشند")
            cur = conn.execute(
                "UPDATE routes SET dest_channel_id=?, updated_at=? WHERE id=? AND deleted=0",
                (dest_id, self.now(), route_id),
            )
            if cur.rowcount != 1:
                raise ValueError("مسیر پیدا نشد")

    def list_routes(self, include_deleted: bool = False) -> list[dict]:
        where = "" if include_deleted else "WHERE r.deleted=0"
        sql = f"""
            SELECT r.*, s.platform AS source_platform, s.external_id AS source_external_id,
                   s.title AS source_title, s.username AS source_username, d.platform AS dest_platform,
                   d.external_id AS dest_external_id, d.title AS dest_title
            FROM routes r
            JOIN channels s ON s.id = r.source_channel_id
            JOIN channels d ON d.id = r.dest_channel_id
            {where}
            ORDER BY r.id
        """
        with self._tx() as conn:
            rows = conn.execute(sql).fetchall()
        return [dict(row) for row in rows]

    def get_route(self, route_id: int) -> dict | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM routes WHERE id=?", (route_id,)).fetchone()
        return _row(row)

    def set_route_enabled(self, route_id: int, enabled: bool) -> None:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE routes SET enabled=?, updated_at=? WHERE id=? AND deleted=0",
                (1 if enabled else 0, self.now(), route_id),
            )
            if cur.rowcount != 1:
                raise ValueError("مسیر پیدا نشد")

    def soft_delete_route(self, route_id: int) -> None:
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE routes SET deleted=1, enabled=0, updated_at=? WHERE id=? AND deleted=0",
                (now, route_id),
            )
            if cur.rowcount != 1:
                raise ValueError("مسیر پیدا نشد")
            conn.execute(
                """UPDATE jobs SET status='cancelled', updated_at=?
                   WHERE route_id=? AND status IN ('queued','retry')""",
                (now, route_id),
            )

    def request_backfill(self, route_id: int, count: int) -> None:
        if count not in {10, 20}:
            raise ValueError("بک‌فیل فقط ۱۰ یا ۲۰ است")
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE routes SET backfill_count=?, backfill_status='pending', backfill_note=NULL, updated_at=?
                   WHERE id=? AND deleted=0""",
                (count, self.now(), route_id),
            )
            if cur.rowcount != 1:
                raise ValueError("مسیر پیدا نشد")

    def next_backfill_route(self) -> dict | None:
        with self._tx() as conn:
            row = conn.execute(
                """SELECT r.*, s.platform AS source_platform, s.external_id AS source_external_id
                   FROM routes r
                   JOIN channels s ON s.id = r.source_channel_id
                   WHERE r.deleted=0 AND r.backfill_count>0 AND r.backfill_status IN ('pending','running')
                   ORDER BY CASE r.backfill_status WHEN 'pending' THEN 0 ELSE 1 END, r.id
                   LIMIT 1"""
            ).fetchone()
        return _row(row)

    def mark_backfill_running(self, route_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE routes SET backfill_status='running', updated_at=? WHERE id=?",
                (self.now(), route_id),
            )

    def finish_backfill(self, route_id: int, status: str, fetched: int | None, note: str | None) -> None:
        if status not in {"done", "partial", "error", "pending"}:
            raise ValueError("وضعیت بک‌فیل نامعتبر است")
        with self._tx() as conn:
            conn.execute(
                """UPDATE routes SET backfill_status=?, backfill_fetched=?, backfill_note=?, updated_at=?
                   WHERE id=?""",
                (status, fetched, note, self.now(), route_id),
            )

    def source_channels_for_routes(self) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute(
                """SELECT DISTINCT c.* FROM channels c
                   JOIN routes r ON r.source_channel_id=c.id
                   WHERE r.deleted=0"""
            ).fetchall()
        return [dict(row) for row in rows]

    # --- ingest / queue ------------------------------------------------------

    def ingest(self, post: NormalizedPost, *, priority: int, limit_bytes: int, origin: str) -> dict:
        """Fan a post out to every non-deleted route for its source and advance the cursor.

        Unsupported and protected parts are stored as terminal jobs plus history
        rows. They are not dropped and they do not block later parts.
        """

        now = self.now()
        stats = {"routes": 0, "enqueued": 0, "duplicates": 0, "terminal": 0}
        with self._tx() as conn:
            routes = conn.execute(
                """SELECT r.id, r.cleanup_enabled, r.cleanup_patterns, r.cleanup_replacement,
                          r.cleanup_cut_from,
                          s.username AS source_username, s.external_id AS source_external_id,
                          s.platform AS source_platform
                   FROM routes r
                   JOIN channels s ON s.id = r.source_channel_id
                   WHERE r.deleted=0 AND s.platform=? AND s.external_id=?""",
                (post.platform, str(post.channel_external_id)),
            ).fetchall()
            channel = conn.execute(
                "SELECT * FROM channels WHERE platform=? AND external_id=?",
                (post.platform, str(post.channel_external_id)),
            ).fetchone()
            parts = list(post.parts)
            if post.protected and not parts:
                parts = [Part(index=0, kind="text", text=post.parts and "" or "")]
            for route in routes:
                stats["routes"] += 1
                for part in parts:
                    status, error = _classify(post, part, limit_bytes)
                    seq_row = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS s FROM jobs WHERE route_id=?",
                        (route["id"],),
                    ).fetchone()
                    source_names = source_usernames_for_cleanup(
                        {
                            "username": route["source_username"],
                            "external_id": route["source_external_id"],
                            "platform": route["source_platform"],
                        }
                    )
                    cleanup_opts = dict(
                        usernames=source_names,
                        extra_patterns=route["cleanup_patterns"] or "",
                        signature=route["cleanup_replacement"] or "",
                        remove_links=bool(int(route["cleanup_enabled"] or 0)),
                        cut_from=route["cleanup_cut_from"] or "",
                    )
                    text_value = part.text
                    caption_value = part.caption
                    if part.kind == "text":
                        text_value = clean_copied_text(text_value or "", **cleanup_opts)
                    else:
                        caption_value = clean_copied_text(caption_value or "", **cleanup_opts)
                    payload = {
                        "text": text_value,
                        "caption": caption_value,
                        "mime": part.mime,
                        "filename": part.filename,
                        "size": part.size,
                        "locator": part.locator or {
                            "platform": post.platform,
                            "channel_id": post.channel_external_id,
                            "message_id": post.message_id,
                            "part_index": part.index,
                        },
                        "timestamp": post.timestamp,
                        "origin": origin,
                    }
                    before = conn.total_changes
                    conn.execute(
                        """INSERT INTO jobs(
                            route_id, priority, seq, source_message_id, part_index, group_id,
                            kind, origin, status, attempts, next_attempt_at, payload_json,
                            last_error, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?,?,?)
                        ON CONFLICT(route_id, source_message_id, part_index) DO NOTHING""",
                        (
                            route["id"],
                            priority,
                            int(seq_row["s"]) + 1,
                            str(post.message_id),
                            int(part.index),
                            post.group_id,
                            part.kind,
                            origin,
                            status,
                            now if status == "queued" else now,
                            json.dumps(payload, ensure_ascii=False),
                            error,
                            now,
                            now,
                        ),
                    )
                    if conn.total_changes == before:
                        stats["duplicates"] += 1
                        continue
                    job_id = int(conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"])
                    if status == "queued":
                        stats["enqueued"] += 1
                    else:
                        stats["terminal"] += 1
                        _insert_history(
                            conn,
                            job_id=job_id,
                            route_id=route["id"],
                            source_message_id=str(post.message_id),
                            part_index=part.index,
                            kind=part.kind,
                            status=status,
                            error=error,
                            dest_message_id=None,
                            attempt=0,
                            now=now,
                        )
            if channel is not None and origin == "live":
                _advance_cursor(conn, channel, post, now)
            elif channel is not None and origin == "backfill":
                # Never move the live cursor backwards. A backfill item newer than
                # the cursor (race with live) still moves it forward.
                if _post_is_newer(channel, post):
                    _advance_cursor(conn, channel, post, now)
        return stats

    def claim_next(self) -> dict | None:
        """Claim the fair head-of-line job.

        Live jobs outrank backfill on the same route. A not-ready live head
        blocks that route's backfill, not other routes. One ``sending`` job
        blocks the route until it finishes.
        """

        now = self.now()
        with self._tx() as conn:
            routes = conn.execute(
                "SELECT id FROM routes WHERE enabled=1 AND deleted=0 ORDER BY id"
            ).fetchall()
            candidates: list[sqlite3.Row] = []
            for route in routes:
                head = _head_ready(conn, int(route["id"]), now)
                if head is not None:
                    candidates.append(head)
            if not candidates:
                return None
            state = conn.execute("SELECT last_route_id FROM rr_state WHERE id=1").fetchone()
            last_id = int(state["last_route_id"]) if state and state["last_route_id"] is not None else 0
            candidates.sort(key=lambda row: int(row["route_id"]))
            picked = next((row for row in candidates if int(row["route_id"]) > last_id), candidates[0])
            cur = conn.execute(
                """UPDATE jobs SET status='sending', updated_at=?
                   WHERE id=? AND status IN ('queued','retry')""",
                (now, picked["id"]),
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                """INSERT INTO rr_state(id, last_route_id) VALUES(1, ?)
                   ON CONFLICT(id) DO UPDATE SET last_route_id=excluded.last_route_id""",
                (int(picked["route_id"]),),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (picked["id"],)).fetchone()
            return dict(row)

    def mark_sent(self, job_id: int, dest_message_id: str) -> bool:
        if not dest_message_id:
            return False
        now = self.now()
        with self._tx() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None or job["status"] != "sending":
                return False
            conn.execute(
                "UPDATE jobs SET status='sent', dest_message_id=?, last_error=NULL, updated_at=? WHERE id=?",
                (dest_message_id, now, job_id),
            )
            _insert_history(
                conn,
                job_id=job_id,
                route_id=job["route_id"],
                source_message_id=job["source_message_id"],
                part_index=job["part_index"],
                kind=job["kind"],
                status="sent",
                error=None,
                dest_message_id=dest_message_id,
                attempt=int(job["attempts"]) + 1,
                now=now,
            )
        return True

    def mark_failed(
        self,
        job_id: int,
        error: str,
        *,
        permanent: bool,
        permanent_status: str,
        max_retries: int,
        base: float,
        maximum: float,
        retry_after: float | None = None,
    ) -> str:
        now = self.now()
        error = redact(error)[:2000]
        with self._tx() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None or job["status"] != "sending":
                return "ignored"
            attempt = int(job["attempts"]) + 1
            status, nxt = plan_failure(
                attempt,
                max_retries,
                permanent=permanent,
                permanent_status=permanent_status,
                now=now,
                base=base,
                maximum=maximum,
                retry_after=retry_after,
            )
            conn.execute(
                """UPDATE jobs SET status=?, attempts=?, next_attempt_at=?, last_error=?, updated_at=?
                   WHERE id=?""",
                (status, attempt, nxt if nxt is not None else now, error, now, job_id),
            )
            hist_status = "error" if status in {"retry", "dead"} else status
            _insert_history(
                conn,
                job_id=job_id,
                route_id=job["route_id"],
                source_message_id=job["source_message_id"],
                part_index=job["part_index"],
                kind=job["kind"],
                status=hist_status,
                error=error,
                dest_message_id=None,
                attempt=attempt,
                now=now,
            )
            return status

    def reset_sending(self) -> int:
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status='queued', updated_at=? WHERE status='sending'",
                (now,),
            )
            return int(cur.rowcount)

    def defer_job(self, job_id: int, seconds: float) -> bool:
        """Put a ``sending`` job back without using up one of its retries (a source
        that is temporarily offline is not the job's fault)."""
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status='retry', next_attempt_at=?, updated_at=? WHERE id=? AND status='sending'",
                (now + float(seconds), now, int(job_id)),
            )
            return cur.rowcount == 1

    def release_stuck_sending(self, older_than: float, exclude_id: int | None = None) -> int:
        """Put orphaned sending jobs back in the queue (keeps their retries).

        exclude_id is the job the sender is working on right now."""
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE jobs SET status='queued', updated_at=?
                   WHERE status='sending' AND updated_at < ? AND id != ?""",
                (self.now(), older_than, int(exclude_id) if exclude_id is not None else -1),
            )
            return int(cur.rowcount)

    def backlog(self) -> dict:
        """What is waiting on enabled routes: ready heads the sender could claim now,
        everything pending, and since when the oldest pending job has been waiting."""
        now = self.now()
        with self._tx() as conn:
            routes = conn.execute("SELECT id FROM routes WHERE enabled=1 AND deleted=0").fetchall()
            ready = sum(1 for route in routes if _head_ready(conn, int(route["id"]), now) is not None)
            row = conn.execute(
                """SELECT COUNT(*) AS n, MIN(j.created_at) AS oldest FROM jobs j
                   JOIN routes r ON r.id = j.route_id
                   WHERE r.enabled=1 AND r.deleted=0 AND j.status IN ('queued','retry','sending')"""
            ).fetchone()
        return {
            "ready": int(ready),
            "pending": int(row["n"] or 0),
            "oldest_pending_at": float(row["oldest"]) if row["oldest"] is not None else None,
        }

    def has_sending(self) -> bool:
        with self._tx() as conn:
            row = conn.execute("SELECT 1 FROM jobs WHERE status='sending' LIMIT 1").fetchone()
        return row is not None

    def queue_counts(self) -> dict[str, int]:
        with self._tx() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def list_history(
        self,
        *,
        route_id: int | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        clauses = []
        args: list[object] = []
        if route_id is not None:
            clauses.append("h.route_id=?")
            args.append(route_id)
        if status:
            clauses.append("h.status=?")
            args.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT h.*, r.name AS route_name
            FROM history h
            LEFT JOIN routes r ON r.id = h.route_id
            {where}
            ORDER BY h.id DESC
            LIMIT ? OFFSET ?
        """
        args.extend([int(limit), int(offset)])
        with self._tx() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(row) for row in rows]

    HEALTH_DEDUPE_SECONDS = 600.0

    def health(self, level: str, component: str, message: str, *, dedupe: bool = True) -> None:
        """Append to the health log. The same warning or error repeated within
        ten minutes is counted, not stored again, and the count is appended to the
        next stored copy."""
        now = self.now()
        clean = redact(message)[:2000]
        if dedupe and level in {"warning", "error"}:
            key = (level, component, clean)
            seen = self._health_seen.get(key)
            if seen is not None and now - seen[0] < self.HEALTH_DEDUPE_SECONDS:
                seen[1] += 1
                return
            suppressed = int(seen[1]) if seen else 0
            if len(self._health_seen) > 500:
                self._health_seen.clear()
            self._health_seen[key] = [now, 0]
            if suppressed:
                clean = f"{clean} (تکرار شده: {suppressed} بار)"[:2000]
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO health_log(level, component, message, created_at) VALUES(?,?,?,?)",
                (level, component, clean, now),
            )
            row = conn.execute("SELECT MAX(id) AS m FROM health_log").fetchone()
            if row and row["m"] and int(row["m"]) > 2000:
                conn.execute("DELETE FROM health_log WHERE id < ?", (int(row["m"]) - 2000,))

    def list_health(self, limit: int = 200) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM health_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def counts_since(self, status: str, since: float) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM history WHERE status=? AND created_at>=?",
                (status, since),
            ).fetchone()
        return int(row["n"])


def _classify(post: NormalizedPost, part: Part, limit_bytes: int) -> tuple[str, str | None]:
    if post.protected:
        return "rejected", PROTECTED_ERROR
    if part.kind not in SUPPORTED_KINDS:
        return "unsupported", KIND_ERRORS.get(part.kind, KIND_ERRORS["other"])
    if part.size is not None and part.size > limit_bytes:
        return "rejected", TOO_LARGE_ERROR
    return "queued", None


def _insert_history(
    conn: sqlite3.Connection,
    *,
    job_id: int | None,
    route_id: int | None,
    source_message_id: str | None,
    part_index: int | None,
    kind: str | None,
    status: str,
    error: str | None,
    dest_message_id: str | None,
    attempt: int | None,
    now: float,
) -> None:
    conn.execute(
        """INSERT INTO history(
            job_id, route_id, source_message_id, part_index, kind, status, error,
            dest_message_id, attempt, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (job_id, route_id, source_message_id, part_index, kind, status, error, dest_message_id, attempt, now),
    )


def _seen_set(channel: sqlite3.Row) -> set[str]:
    try:
        data = json.loads(channel["seen_ids_json"] or "[]")
    except json.JSONDecodeError:
        data = []
    return {str(item) for item in data}


def _post_is_newer(channel: sqlite3.Row, post: NormalizedPost) -> bool:
    if post.platform == "telegram":
        return is_new_telegram(post.message_id, channel["last_seen_id"], bool(channel["cursor_ready"]))
    return is_new_whatsapp(
        post.message_id,
        float(post.timestamp or 0),
        cursor_id=channel["last_seen_id"],
        cursor_ts=channel["last_seen_ts"],
        seen_ids=_seen_set(channel),
        cursor_ready=bool(channel["cursor_ready"]),
    )


def _advance_cursor(conn: sqlite3.Connection, channel: sqlite3.Row, post: NormalizedPost, now: float) -> None:
    if post.platform == "telegram":
        try:
            new_id = int(post.message_id)
            old_id = int(channel["last_seen_id"] or 0)
        except (TypeError, ValueError):
            new_id, old_id = 0, 0
        if new_id <= old_id and channel["cursor_ready"]:
            return
        conn.execute(
            """UPDATE channels SET cursor_ready=1, last_seen_id=?, last_seen_ts=?, updated_at=? WHERE id=?""",
            (str(post.message_id), float(post.timestamp or 0), now, channel["id"]),
        )
        channel_update_local(channel, str(post.message_id), float(post.timestamp or 0), [])
        return
    ts = float(post.timestamp or 0)
    seen = _seen_set(channel)
    cursor_ts = channel["last_seen_ts"]
    if cursor_ts is not None and ts < float(cursor_ts):
        return
    if cursor_ts is None or ts > float(cursor_ts):
        seen = {post.message_id}
    else:
        seen.add(post.message_id)
        if len(seen) > 100:
            seen = set(list(seen)[-100:])
    conn.execute(
        """UPDATE channels SET cursor_ready=1, last_seen_id=?, last_seen_ts=?, seen_ids_json=?, updated_at=?
           WHERE id=?""",
        (post.message_id, ts, json.dumps(sorted(seen)), now, channel["id"]),
    )
    channel_update_local(channel, post.message_id, ts, sorted(seen))


def channel_update_local(channel: sqlite3.Row, message_id: str, ts: float, seen: list[str]) -> None:
    """sqlite3.Row is immutable. Callers that need a refreshed cursor re-read it.

    The in-transaction fan-out only advances once per post, so a stale row inside
    this call is fine. The helper exists to make that explicit.
    """

    del channel, message_id, ts, seen


def _head_ready(conn: sqlite3.Connection, route_id: int, now: float) -> sqlite3.Row | None:
    busy = conn.execute(
        "SELECT 1 FROM jobs WHERE route_id=? AND status='sending' LIMIT 1",
        (route_id,),
    ).fetchone()
    if busy:
        return None
    for priority in (PRIORITY_LIVE, PRIORITY_BACKFILL):
        head = conn.execute(
            """SELECT id, status, next_attempt_at, seq, route_id FROM jobs
               WHERE route_id=? AND priority=? AND status IN ('queued','retry','sending')
               ORDER BY seq ASC LIMIT 1""",
            (route_id, priority),
        ).fetchone()
        if head is None:
            continue
        if head["status"] == "sending":
            return None
        if head["status"] in {"queued", "retry"} and float(head["next_attempt_at"]) <= now:
            return head
        return None
    return None


def _ensure_route_cleanup_columns(conn: sqlite3.Connection) -> None:
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(routes)")}
    wanted = {
        "cleanup_enabled": "INTEGER NOT NULL DEFAULT 1",
        "cleanup_patterns": "TEXT NOT NULL DEFAULT ''",
        "cleanup_replacement": "TEXT NOT NULL DEFAULT ''",
        "cleanup_cut_from": "TEXT NOT NULL DEFAULT ''",
    }
    for name, typ in wanted.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE routes ADD COLUMN {name} {typ}")


def _validated_cleanup_patterns(raw: str | None) -> str:
    text = raw or ""
    if len(text) > 20000:
        raise ValueError("متن‌های حذف طولانی‌تر از حد مجاز است.")
    parse_cleanup_patterns(text)
    return text


def _validated_cleanup_replacement(raw: str | None) -> str:
    text = raw or ""
    if len(text) > 2000:
        raise ValueError("امضای کانال طولانی‌تر از حد مجاز است.")
    return text


def _validated_cleanup_cut_from(raw: str | None) -> str:
    text = (raw or "").strip()
    if len(text) > 500:
        raise ValueError("عبارت برش طولانی‌تر از حد مجاز است.")
    return text
