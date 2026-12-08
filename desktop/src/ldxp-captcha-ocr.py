#!/usr/bin/env python3
"""Line-delimited JSON OCR worker for pay.ldxp.cn captchas.

Each stdin line: ``{"id":1,"image_b64":"..."}``
Each stdout line: ``{"id":1,"ok":true,"raw":"...","answers":["..."]}``
or ``{"id":1,"ok":false,"error":"..."}``.

First stdout line is a readiness banner (no id):
``{"ok":true,"ready":true,"ocr":true}``.
"""
from __future__ import annotations

import base64
import json
import re
import sys

_OCR = None
_OCR_ERROR: str | None = None

_ARITH = re.compile(
    r"(\d+)\s*([+\-x×*\/÷])\s*(\d+)",
    re.IGNORECASE,
)


def _load_ocr() -> None:
    global _OCR, _OCR_ERROR
    if _OCR is not None or _OCR_ERROR is not None:
        return
    try:
        import ddddocr  # type: ignore

        _OCR = ddddocr.DdddOcr(show_ad=False)
    except Exception as exc:  # pragma: no cover - depends on optional dep
        _OCR_ERROR = f"ddddocr unavailable: {exc}"


def _clean_alnum(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())


def _arith_answer(text: str) -> str | None:
    match = _ARITH.search(text.replace("＝", "=").replace("?", "").replace("？", ""))
    if not match:
        return None
    left = int(match.group(1))
    op = match.group(2)
    right = int(match.group(3))
    if op == "+":
        return str(left + right)
    if op == "-":
        return str(left - right)
    if op in {"x", "×", "*"}:
        return str(left * right)
    if op in {"/", "÷"} and right != 0 and left % right == 0:
        return str(left // right)
    return None


def _answers_for(raw: str) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(value: str | None) -> None:
        if not value or value in seen:
            return
        seen.add(value)
        ordered.append(value)

    arith = _arith_answer(raw)
    add(arith)
    # When the captcha is arithmetic ("3+2=?"), alnum-stripping would yield
    # junk like "32" — skip that path if we already have a numeric answer.
    if not arith:
        cleaned = _clean_alnum(raw)
        add(cleaned)
        if cleaned:
            add(cleaned.lower())
            add(cleaned.upper())
    return ordered


def _classify(image: bytes) -> dict:
    _load_ocr()
    if _OCR is None:
        return {"ok": False, "error": _OCR_ERROR or "ocr not loaded"}
    raw = str(_OCR.classification(image) or "")
    answers = _answers_for(raw)
    return {"ok": True, "raw": raw, "answers": answers}


def _handle(payload: dict) -> dict:
    image_b64 = payload.get("image_b64")
    if not isinstance(image_b64, str) or not image_b64:
        return {"ok": False, "error": "image_b64 required"}
    try:
        image = base64.b64decode(image_b64)
    except Exception as exc:
        return {"ok": False, "error": f"bad base64: {exc}"}
    if not image:
        return {"ok": False, "error": "empty image"}
    return _classify(image)


def main() -> int:
    _load_ocr()
    ready = {
        "ok": True,
        "ready": True,
        "ocr": _OCR is not None,
        "error": _OCR_ERROR,
    }
    sys.stdout.write(json.dumps(ready, ensure_ascii=False) + "\n")
    sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            payload = json.loads(line)
            if not isinstance(payload, dict):
                result = {"ok": False, "error": "payload must be object"}
            else:
                req_id = payload.get("id")
                if payload.get("cmd") == "ping":
                    result = {"ok": True, "pong": True, "ocr": _OCR is not None}
                else:
                    result = _handle(payload)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        if req_id is not None:
            result = {**result, "id": req_id}
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
