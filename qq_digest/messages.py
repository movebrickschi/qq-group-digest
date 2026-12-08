"""Extract group chat messages from decrypted NTQQ SQLite databases."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .proto_text import extract_text_from_40800
from .ui import console

NOISE_RE = re.compile(
    r"^[\s\W_]*$"
    r"|^(哈+|啊+|嗯+|哦+|嘿+|呵+|嗨+|哈哈哈+|hhhh+|ok|好的?|收到|1|\+1|草|卧槽)+$",
    re.IGNORECASE,
)
CQ_RE = re.compile(r"\[CQ:[^\]]+\]")
TAG_RE = re.compile(r"<[^>]+>")
HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
UID_RE = re.compile(r"^u_[A-Za-z0-9_-]+$")


@dataclass
class ChatMessage:
    group_id: str
    group_name: str
    sender_id: str
    sender_name: str
    text: str
    timestamp_ms: int

    @property
    def timestamp(self) -> float:
        return self.timestamp_ms / 1000.0


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_query(path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Run a query; on malformed-page errors, fall back to empty."""
    try:
        conn = _connect(path)
        try:
            return list(conn.execute(sql, params))
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        console.print(f"[yellow]查询失败（可能部分页损坏）: {e}[/yellow]")
        return []


def load_group_names(group_info_db: Path | None) -> dict[str, str]:
    names: dict[str, str] = {}
    if not group_info_db or not group_info_db.is_file():
        return names
    rows = _safe_query(
        group_info_db,
        'SELECT "60001", "60221", "60007" FROM group_list',
    )
    for row in rows:
        gid = str(row[0] or "").strip()
        alt = str(row[1] or "").strip()
        name = str(row[2] or "").strip()
        if not name:
            continue
        if gid:
            names[gid] = name
        if alt:
            names[alt] = name
    console.print(f"已加载群名 {len(names)} 条")
    return names


def _extract_strings(blob: bytes | str | None) -> str:
    if blob is None:
        return ""
    if isinstance(blob, str):
        return blob.strip()
    data = bytes(blob)
    parts: list[str] = []
    for match in re.finditer(
        rb"[\x09\x0a\x0d\x20-\x7e\xc2-\xf4][\x09\x0a\x0d\x20-\x7e\x80-\xbf]{1,}",
        data,
    ):
        try:
            text = match.group().decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if len(text) < 2:
            continue
        if HEX_KEY_RE.fullmatch(text) or UID_RE.fullmatch(text):
            continue
        if text.startswith(("http://", "https://")) or len(text) >= 2:
            parts.append(text)

    cleaned: list[str] = []
    seen: set[str] = set()
    for p in parts:
        p2 = clean_text(p)
        if len(p2) < 2 or p2 in seen:
            continue
        seen.add(p2)
        cleaned.append(p2)
    if not cleaned:
        return ""
    cleaned.sort(key=len, reverse=True)
    # Prefer the longest Chinese/meaningful segment; drop tiny fragments
    best = cleaned[0]
    extras = [
        c
        for c in cleaned[1:]
        if len(c) >= 4 and c not in best and best not in c and not c.isascii()
    ]
    if extras:
        return best
    return best


def clean_text(text: str) -> str:
    text = CQ_RE.sub("", text)
    text = TAG_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def is_noise(text: str) -> bool:
    t = text.strip()
    if len(t) < 2:
        return True
    if NOISE_RE.match(t):
        return True
    if re.fullmatch(r"\[[^\]]{1,30}\]", t):
        return True
    if t in {"[图片]", "[动画表情]", "[表情]", "[语音]", "[视频]", "[文件]", "[戳一戳]"}:
        return True
    # protobuf leftovers
    if t.startswith(("u_", "nt_", "appid=")) and len(t) < 40:
        return True
    return False


def _norm_ts_ms(raw: int) -> int:
    if raw <= 0:
        return 0
    # seconds → ms
    if raw < 10_000_000_000:
        return raw * 1000
    return raw


def _fetch_blob(path: Path, rowid: int) -> bytes | None:
    try:
        conn = _connect(path)
        try:
            row = conn.execute(
                'SELECT "40800" FROM group_msg_table WHERE rowid = ?', (rowid,)
            ).fetchone()
            if not row or row[0] is None:
                return None
            return bytes(row[0])
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return None


def fetch_group_messages(
    nt_msg_db: Path,
    *,
    since_ms: int,
    group_names: dict[str, str] | None = None,
    whitelist: list[str] | None = None,
    max_per_group: int = 300,
) -> dict[str, list[ChatMessage]]:
    """Return messages grouped by group_id since since_ms."""
    group_names = group_names or {}
    whitelist_set = set(whitelist or [])
    since_sec = since_ms // 1000 if since_ms > 10_000_000_000 else since_ms

    # Metadata only — avoids some corrupt overflow pages until needed
    meta_rows = _safe_query(
        nt_msg_db,
        'SELECT rowid, "40021", "40020", "40093", "40090", "40050" '
        "FROM group_msg_table "
        'WHERE CAST("40050" AS INTEGER) >= ? '
        'ORDER BY CAST("40050" AS INTEGER) ASC',
        (since_sec,),
    )
    console.print(f"时间窗内群消息元数据: {len(meta_rows)} 条")

    by_group: dict[str, list[ChatMessage]] = {}
    used = 0
    skipped_noise = 0
    skipped_blob = 0

    blob_conn = _connect(nt_msg_db)
    try:
        for row in meta_rows:
            rowid = int(row[0])
            gid = str(row[1] or "").strip()
            if not gid:
                continue
            if whitelist_set and gid not in whitelist_set:
                continue

            sender_id = str(row[2] or "").strip()
            sender_name = (
                str(row[3] or "").strip()
                or str(row[4] or "").strip()
                or sender_id
                or "未知"
            )
            try:
                ts_ms = _norm_ts_ms(int(row[5] or 0))
            except (TypeError, ValueError):
                continue
            if ts_ms < since_ms:
                continue

            try:
                brow = blob_conn.execute(
                    'SELECT "40800" FROM group_msg_table WHERE rowid = ?', (rowid,)
                ).fetchone()
                blob = bytes(brow[0]) if brow and brow[0] is not None else None
            except sqlite3.DatabaseError:
                skipped_blob += 1
                try:
                    blob_conn.close()
                except sqlite3.Error:
                    pass
                blob_conn = _connect(nt_msg_db)
                continue

            if blob is None:
                skipped_blob += 1
                continue
            text = clean_text(extract_text_from_40800(blob))
            if is_noise(text):
                skipped_noise += 1
                continue

            msg = ChatMessage(
                group_id=gid,
                group_name=group_names.get(gid, gid),
                sender_id=sender_id,
                sender_name=sender_name,
                text=text,
                timestamp_ms=ts_ms,
            )
            by_group.setdefault(gid, []).append(msg)
            used += 1
    finally:
        try:
            blob_conn.close()
        except sqlite3.Error:
            pass

    for gid, msgs in list(by_group.items()):
        if len(msgs) > max_per_group:
            by_group[gid] = msgs[-max_per_group:]

    console.print(
        f"有效文本 {used} 条 / 噪声 {skipped_noise} / 损坏跳过 {skipped_blob} / 群 {len(by_group)}"
    )
    return by_group


def inspect_db(path: Path) -> str:
    conn = _connect(path)
    try:
        lines = [f"DB: {path}", "Tables:"]
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        for t in tables:
            if "fts" in t.lower() and t.lower().endswith(("_data", "_idx", "_docsize", "_config")):
                continue
            try:
                cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')]
                n = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                lines.append(f"  - {t} ({n} rows) cols={cols[:20]}")
            except sqlite3.Error as e:
                lines.append(f"  - {t} (ERR: {e})")
        return "\n".join(lines)
    finally:
        conn.close()


def since_ms_from_hours(hours: int) -> int:
    return int((time.time() - hours * 3600) * 1000)
