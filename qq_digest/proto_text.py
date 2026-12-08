"""Minimal protobuf walker to extract NTQQ message text (field 45101)."""

from __future__ import annotations

import struct
from typing import Iterable


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    result = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7
        if shift > 70:
            break
    raise ValueError("bad varint")


def iter_protobuf_fields(buf: bytes) -> Iterable[tuple[int, int, bytes | int]]:
    """Yield (field_number, wire_type, value_bytes_or_varint)."""
    i = 0
    n = len(buf)
    while i < n:
        try:
            key, i = _read_varint(buf, i)
        except ValueError:
            break
        field_no = key >> 3
        wire = key & 7
        if field_no == 0:
            break
        if wire == 0:  # varint
            try:
                val, i = _read_varint(buf, i)
            except ValueError:
                break
            yield field_no, wire, val
        elif wire == 1:  # 64-bit
            if i + 8 > n:
                break
            yield field_no, wire, buf[i : i + 8]
            i += 8
        elif wire == 2:  # length-delimited
            try:
                ln, i = _read_varint(buf, i)
            except ValueError:
                break
            if ln < 0 or i + ln > n:
                break
            yield field_no, wire, buf[i : i + ln]
            i += ln
        elif wire == 5:  # 32-bit
            if i + 4 > n:
                break
            yield field_no, wire, buf[i : i + 4]
            i += 4
        else:
            break


def extract_text_from_40800(blob: bytes | None) -> str:
    """Extract plain text from NTQQ MsgBody protobuf (column 40800)."""
    if not blob:
        return ""
    data = bytes(blob)
    texts: list[str] = []

    def walk(buf: bytes, depth: int = 0) -> None:
        if depth > 8 or not buf:
            return
        for field_no, wire, value in iter_protobuf_fields(buf):
            if wire != 2 or not isinstance(value, (bytes, bytearray)):
                continue
            raw = bytes(value)
            # 45101 = text content
            if field_no == 45101:
                try:
                    s = raw.decode("utf-8").strip()
                except UnicodeDecodeError:
                    s = ""
                if s:
                    texts.append(s)
                continue
            # 45815 / 47602 often sticker description like [动画表情]
            if field_no in {45815, 47602, 45602}:
                try:
                    s = raw.decode("utf-8").strip()
                except UnicodeDecodeError:
                    s = ""
                if s.startswith("[") and s.endswith("]") and s not in texts:
                    texts.append(s)
                continue
            # Nested messages: 40800 container / elements / reply wrappers
            if field_no in {40800, 47423, 47901, 48210} or depth == 0:
                walk(raw, depth + 1)
            elif 45000 <= field_no <= 49200 or 80800 <= field_no <= 81000:
                # Heuristic: try nest if it looks like protobuf (starts with plausible key)
                if raw and raw[0] > 0:
                    walk(raw, depth + 1)

    # Outer blob itself may already be MsgBody or a single MsgContent
    walk(data, 0)
    # Also try wrapping: sometimes top-level is repeated content without outer tag
    if not texts:
        walk(data, 1)

    # Deduplicate preserve order
    out: list[str] = []
    seen: set[str] = set()
    for t in texts:
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    return "".join(out) if len(out) <= 1 else " ".join(out)
