"""SQLite store for OneBot group messages."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..messages import ChatMessage, since_ms_from_hours
from .parse import dumps_event, message_id_of


class MessageStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT,
                    group_id TEXT NOT NULL,
                    group_name TEXT,
                    sender_id TEXT,
                    sender_name TEXT,
                    text TEXT NOT NULL,
                    timestamp_ms INTEGER NOT NULL,
                    raw_json TEXT,
                    created_at INTEGER NOT NULL,
                    UNIQUE(message_id, group_id)
                );
                CREATE INDEX IF NOT EXISTS idx_messages_group_ts
                    ON messages(group_id, timestamp_ms);
                CREATE TABLE IF NOT EXISTS group_meta (
                    group_id TEXT PRIMARY KEY,
                    group_name TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )

    def upsert_group_name(self, group_id: str, group_name: str) -> None:
        if not group_id or not group_name or group_name == group_id:
            return
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO group_meta(group_id, group_name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    group_name=excluded.group_name,
                    updated_at=excluded.updated_at
                """,
                (group_id, group_name, now),
            )

    def insert_message(self, msg: ChatMessage, *, event: dict | None = None) -> bool:
        """Insert message. Returns False if duplicate / skipped."""
        mid = message_id_of(event) if event else ""
        if not mid:
            # SQLite UNIQUE allows multiple NULLs; synthesize a stable key
            mid = (
                f"{msg.group_id}:{msg.timestamp_ms}:{msg.sender_id}:"
                f"{hash(msg.text) & 0xFFFFFFFF:x}"
            )
        raw = dumps_event(event) if event else None
        now = int(time.time())
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO messages(
                        message_id, group_id, group_name, sender_id, sender_name,
                        text, timestamp_ms, raw_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        msg.group_id,
                        msg.group_name,
                        msg.sender_id,
                        msg.sender_name,
                        msg.text,
                        msg.timestamp_ms,
                        raw,
                        now,
                    ),
                )
            if msg.group_name and msg.group_name != msg.group_id:
                self.upsert_group_name(msg.group_id, msg.group_name)
            return True
        except sqlite3.IntegrityError:
            return False

    def group_names(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT group_id, group_name FROM group_meta").fetchall()
        return {str(r["group_id"]): str(r["group_name"]) for r in rows}

    def fetch_group_messages(
        self,
        *,
        lookback_hours: int,
        whitelist: list[str] | None = None,
        max_per_group: int = 300,
    ) -> dict[str, list[ChatMessage]]:
        since_ms = since_ms_from_hours(lookback_hours)
        whitelist_set = set(whitelist or [])
        names = self.group_names()

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT group_id, group_name, sender_id, sender_name, text, timestamp_ms
                FROM messages
                WHERE timestamp_ms >= ?
                ORDER BY timestamp_ms ASC
                """,
                (since_ms,),
            ).fetchall()

        by_group: dict[str, list[ChatMessage]] = {}
        for row in rows:
            gid = str(row["group_id"])
            if whitelist_set and gid not in whitelist_set:
                continue
            gname = (
                names.get(gid)
                or str(row["group_name"] or "").strip()
                or gid
            )
            msg = ChatMessage(
                group_id=gid,
                group_name=gname,
                sender_id=str(row["sender_id"] or ""),
                sender_name=str(row["sender_name"] or row["sender_id"] or "未知"),
                text=str(row["text"] or ""),
                timestamp_ms=int(row["timestamp_ms"] or 0),
            )
            by_group.setdefault(gid, []).append(msg)

        for gid, msgs in list(by_group.items()):
            if len(msgs) > max_per_group:
                by_group[gid] = msgs[-max_per_group:]
        return by_group

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            groups = conn.execute(
                "SELECT COUNT(DISTINCT group_id) FROM messages"
            ).fetchone()[0]
            latest = conn.execute(
                "SELECT MAX(timestamp_ms) FROM messages"
            ).fetchone()[0]
        return {
            "messages": int(total or 0),
            "groups": int(groups or 0),
            "latest_timestamp_ms": int(latest or 0),
        }

    def group_counts(
        self, *, lookback_hours: int, limit: int = 40
    ) -> list[dict[str, str | int]]:
        """Active groups in the lookback window, sorted by message count."""
        since_ms = since_ms_from_hours(lookback_hours)
        names = self.group_names()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT group_id,
                       MAX(group_name) AS group_name,
                       COUNT(*) AS cnt,
                       MAX(timestamp_ms) AS latest_ms
                FROM messages
                WHERE timestamp_ms >= ?
                GROUP BY group_id
                ORDER BY cnt DESC
                LIMIT ?
                """,
                (since_ms, limit),
            ).fetchall()
        out: list[dict[str, str | int]] = []
        for row in rows:
            gid = str(row["group_id"])
            gname = names.get(gid) or str(row["group_name"] or "").strip() or gid
            out.append(
                {
                    "group_id": gid,
                    "group_name": gname,
                    "count": int(row["cnt"] or 0),
                    "latest_timestamp_ms": int(row["latest_ms"] or 0),
                }
            )
        return out

    def sender_counts(
        self, *, lookback_hours: int, sort_by: str = "count", limit: int = 50
    ) -> list[dict[str, str | int]]:
        """Active senders in the lookback window, across every group.

        ``sort_by`` is "count" (most messages) or "latest" (most recent
        message). The value is mapped to a fixed ORDER BY here rather than
        interpolated, so no caller string reaches the SQL.
        """
        since_ms = since_ms_from_hours(lookback_hours)
        order = "latest_ms DESC" if sort_by == "latest" else "cnt DESC"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT sender_id,
                       MAX(sender_name) AS sender_name,
                       COUNT(*) AS cnt,
                       COUNT(DISTINCT group_id) AS group_count,
                       MAX(timestamp_ms) AS latest_ms
                FROM messages
                WHERE timestamp_ms >= ?
                  AND sender_id IS NOT NULL
                  AND sender_id != ''
                GROUP BY sender_id
                ORDER BY {order}
                LIMIT ?
                """,
                (since_ms, limit),
            ).fetchall()
        out: list[dict[str, str | int]] = []
        for row in rows:
            sid = str(row["sender_id"])
            out.append(
                {
                    "sender_id": sid,
                    "sender_name": str(row["sender_name"] or sid),
                    "count": int(row["cnt"] or 0),
                    "group_count": int(row["group_count"] or 0),
                    "latest_timestamp_ms": int(row["latest_ms"] or 0),
                }
            )
        return out
