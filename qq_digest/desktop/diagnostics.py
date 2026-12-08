"""Secret-safe diagnostics, bounded retries, and rotating desktop logs."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, TypeVar

_REDACTED = "[REDACTED]"
_MAX_DIAGNOSTIC_TEXT = 2_000
_DATA_URI = re.compile(
    r"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=_\r\n-]+",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\bBearer\s+[^\s,;]+", re.IGNORECASE)
_URL = re.compile(r"\b(?:https?|wss?)://[^\s<>\"']+", re.IGNORECASE)
_SENSITIVE_NAME = re.compile(
    r"(?:authorization|proxy-authorization|credential|cookie|set-cookie|"
    r"access[_-]?token|token|secret|password|passwd|qrcode|qr[_-]?code|"
    r"uin|self[_-]?id|"
    r"[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|CREDENTIAL|COOKIE|QRCODE|QR_CODE|UIN)[A-Z0-9_]*)",
    re.IGNORECASE,
)
_SENSITIVE_ASSIGNMENT = re.compile(
    rf"(\b{_SENSITIVE_NAME.pattern}\b\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;\]\}}]+)",
    re.IGNORECASE,
)

_T = TypeVar("_T")


class RetryCancelledError(RuntimeError):
    """A retry sequence was interrupted by shutdown."""


class RetryExhaustedError(RuntimeError):
    """A retry sequence reached its attempt or time budget."""

    def __init__(self, attempts: int) -> None:
        super().__init__("重试预算已耗尽")
        self.attempts = attempts


def _redact_url(match: re.Match[str]) -> str:
    value = match.group(0)
    query = value.find("?")
    if query < 0:
        return value
    trailing = ""
    while value and value[-1] in ".),;]}":
        trailing = value[-1] + trailing
        value = value[:-1]
    query = value.find("?")
    return f"{value[:query]}?{_REDACTED}{trailing}"


def redact_text(value: object, *, max_length: int = _MAX_DIAGNOSTIC_TEXT) -> str:
    """Redact common desktop credentials before text crosses a trust boundary."""
    if not isinstance(max_length, int) or max_length < 32:
        raise ValueError("max_length 必须至少为 32")
    text = str(value).replace("\x00", "")
    text = _DATA_URI.sub(f"data:image/{_REDACTED}", text)
    text = _BEARER.sub(f"Bearer {_REDACTED}", text)
    text = _URL.sub(_redact_url, text)
    text = _SENSITIVE_ASSIGNMENT.sub(lambda match: f"{match.group(1)}{_REDACTED}", text)
    text = " ".join(text.split())
    return text[:max_length]


def _sensitive_key(value: object) -> bool:
    return isinstance(value, str) and _SENSITIVE_NAME.fullmatch(value.strip()) is not None


def redact_data(value: Any, *, _depth: int = 0) -> Any:
    """Return a JSON-like copy with sensitive keys and strings redacted."""
    if _depth > 20:
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(key): (
                _REDACTED
                if _sensitive_key(key)
                else redact_data(item, _depth=_depth + 1)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_data(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(value)


def safe_error_message(
    value: object,
    *,
    fallback: str = "操作失败",
    max_length: int = 240,
) -> str:
    """Produce bounded, redacted error text with a stable fallback."""
    text = redact_text(value, max_length=max_length).strip()
    return text or fallback


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record), max_length=8_192)


def configure_rotating_logger(
    directory: Path,
    *,
    logger_name: str = "qqdigest.desktop",
    filename: str = "desktop-runtime.log",
    max_bytes: int = 1_048_576,
    backup_count: int = 3,
) -> logging.Logger:
    """Create one non-propagating rotating logger that redacts before disk I/O."""
    root = Path(directory)
    if not root.is_absolute():
        raise ValueError("日志目录必须是绝对路径")
    if root.exists() and root.is_symlink():
        raise ValueError("日志目录不能是符号链接")
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("日志目录无效")
    if Path(filename).name != filename or not filename:
        raise ValueError("日志文件名无效")
    if not isinstance(max_bytes, int) or max_bytes < 128:
        raise ValueError("日志轮转大小无效")
    if not isinstance(backup_count, int) or not 1 <= backup_count <= 20:
        raise ValueError("日志保留数量无效")

    target = (root / filename).resolve(strict=False)
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers:
        if getattr(handler, "_qqdigest_target", None) == target:
            return logger
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    handler = RotatingFileHandler(
        target,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=False,
    )
    handler._qqdigest_target = target  # type: ignore[attr-defined]
    handler.setFormatter(
        _RedactingFormatter("%(asctime)s level=%(levelname)s %(message)s")
    )
    logger.addHandler(handler)
    return logger


def _default_wait(delay: float) -> bool:
    time.sleep(delay)
    return False


@dataclass(frozen=True)
class RetryPolicy:
    """Bound retries by count, exponential delay, deadline, and cancellation."""

    max_attempts: int = 4
    initial_delay: float = 0.25
    multiplier: float = 2.0
    max_delay: float = 2.0
    timeout: float = 10.0

    def __post_init__(self) -> None:
        if not isinstance(self.max_attempts, int) or not 1 <= self.max_attempts <= 100:
            raise ValueError("最大重试次数无效")
        if self.initial_delay < 0 or self.initial_delay > 60:
            raise ValueError("初始重试延迟无效")
        if self.multiplier < 1 or self.multiplier > 10:
            raise ValueError("重试倍率无效")
        if self.max_delay < self.initial_delay or self.max_delay > 300:
            raise ValueError("最大重试延迟无效")
        if self.timeout <= 0 or self.timeout > 3_600:
            raise ValueError("重试截止时间无效")

    def delay_after(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError("attempt 必须从 1 开始")
        return min(
            self.initial_delay * (self.multiplier ** (attempt - 1)),
            self.max_delay,
        )

    def run(
        self,
        operation: Callable[[int], _T],
        *,
        retry_if: Callable[[BaseException], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] = _default_wait,
        cancelled: Callable[[], bool] | None = None,
    ) -> _T:
        retry_if = retry_if or (lambda _error: True)
        cancelled = cancelled or (lambda: False)
        started = clock()
        deadline = started + self.timeout
        failures = 0

        for attempt in range(1, self.max_attempts + 1):
            if cancelled():
                raise RetryCancelledError("重试已取消")
            if attempt > 1 and clock() >= deadline:
                raise RetryExhaustedError(failures)
            try:
                return operation(attempt)
            except RetryCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - caller controls retry predicate
                failures = attempt
                if not retry_if(exc):
                    raise
                if attempt >= self.max_attempts:
                    raise RetryExhaustedError(failures) from exc
                remaining = deadline - clock()
                if remaining <= 0:
                    raise RetryExhaustedError(failures) from exc
                delay = min(self.delay_after(attempt), remaining)
                if wait(delay) or cancelled():
                    raise RetryCancelledError("重试已取消") from exc

        raise RetryExhaustedError(failures)


__all__ = [
    "RetryCancelledError",
    "RetryExhaustedError",
    "RetryPolicy",
    "configure_rotating_logger",
    "redact_data",
    "redact_text",
    "safe_error_message",
]
