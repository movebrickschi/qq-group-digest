"""Parse OneBot v11 events into ChatMessage."""

from __future__ import annotations

import json
from typing import Any

from ..messages import ChatMessage, clean_text, is_noise


def _segments_to_text(message: Any) -> str:
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    if not isinstance(message, list):
        return str(message)

    parts: list[str] = []
    for seg in message:
        if isinstance(seg, str):
            parts.append(seg)
            continue
        if not isinstance(seg, dict):
            continue
        seg_type = seg.get("type")
        data = seg.get("data") or {}
        if seg_type == "text":
            parts.append(str(data.get("text", "")))
        elif seg_type == "at":
            qq = data.get("qq", "")
            name = data.get("name") or qq
            parts.append(f"@{name}")
        elif seg_type == "reply":
            parts.append("[回复]")
        elif seg_type == "image":
            parts.append("[图片]")
        elif seg_type == "face":
            parts.append("[表情]")
        elif seg_type == "record":
            parts.append("[语音]")
        elif seg_type == "video":
            parts.append("[视频]")
        elif seg_type == "file":
            parts.append("[文件]")
        elif seg_type == "share":
            parts.append(str(data.get("url") or data.get("title") or "[分享]"))
        elif seg_type == "json":
            parts.append("[卡片]")
        else:
            # keep unknown types out of summary noise
            continue
    return "".join(parts)


def extract_text(event: dict[str, Any]) -> str:
    raw = event.get("raw_message")
    if isinstance(raw, str) and raw.strip():
        return clean_text(raw)
    return clean_text(_segments_to_text(event.get("message")))


def event_to_message(event: dict[str, Any]) -> ChatMessage | None:
    """Convert a group message event; return None if not usable."""
    if event.get("post_type") != "message":
        return None
    if event.get("message_type") != "group":
        return None

    group_id = str(event.get("group_id") or "").strip()
    if not group_id:
        return None

    text = extract_text(event)
    if is_noise(text):
        return None

    sender = event.get("sender") or {}
    sender_id = str(event.get("user_id") or sender.get("user_id") or "").strip()
    sender_name = (
        str(sender.get("card") or "").strip()
        or str(sender.get("nickname") or "").strip()
        or sender_id
        or "未知"
    )

    try:
        ts = int(event.get("time") or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts <= 0:
        import time

        ts = int(time.time())
    ts_ms = ts * 1000 if ts < 10_000_000_000 else ts

    group_name = str(event.get("group_name") or "").strip() or group_id

    return ChatMessage(
        group_id=group_id,
        group_name=group_name,
        sender_id=sender_id,
        sender_name=sender_name,
        text=text,
        timestamp_ms=ts_ms,
    )


def message_id_of(event: dict[str, Any]) -> str:
    mid = event.get("message_id")
    if mid is None:
        return ""
    return str(mid)


def dumps_event(event: dict[str, Any]) -> str:
    return json.dumps(event, ensure_ascii=False, separators=(",", ":"))
