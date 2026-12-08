"""Secret-safe diagnostics, bounded retries, and rotating desktop logs."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from qq_digest.desktop.diagnostics import (
    RetryCancelledError,
    RetryExhaustedError,
    RetryPolicy,
    configure_rotating_logger,
    redact_data,
    redact_text,
)


CANARIES = {
    "bearer-canary",
    "credential-canary",
    "cookie-canary",
    "token-canary",
    "password-canary",
    "url-canary",
    "qr-canary",
    "env-canary",
    "uin-canary",
    "png-canary",
}


def test_redact_text_removes_credentials_queries_qr_data_and_environment() -> None:
    raw = (
        "Authorization: Bearer bearer-canary; Credential=credential-canary; "
        "Cookie: sid=cookie-canary; token=token-canary; password=password-canary; "
        "url=https://127.0.0.1:45123/start?token=url-canary&uin=uin-canary; "
        "qrcode=qr-canary; NAPCAT_WEBUI_SECRET_KEY=env-canary; "
        "data:image/png;base64,png-canary"
    )

    redacted = redact_text(raw)

    assert all(canary not in redacted for canary in CANARIES)
    assert "[REDACTED]" in redacted
    assert len(redacted) <= 2_000


def test_redact_data_recurses_and_redacts_sensitive_keys() -> None:
    value = {
        "component": "runtime",
        "nested": {
            "access_token": "token-canary",
            "headers": {"Cookie": "cookie-canary"},
            "message": "Bearer bearer-canary",
        },
        "items": ["https://localhost/path?credential=credential-canary"],
    }

    redacted = redact_data(value)

    rendered = repr(redacted)
    assert all(canary not in rendered for canary in CANARIES)
    assert redacted["component"] == "runtime"
    assert redacted["nested"]["access_token"] == "[REDACTED]"


def test_rotating_logger_redacts_before_writing_and_bounds_backups(
    tmp_path: Path,
) -> None:
    logger = configure_rotating_logger(
        tmp_path,
        logger_name="qqdigest-test-rotation",
        filename="desktop.log",
        max_bytes=220,
        backup_count=2,
    )
    try:
        for index in range(30):
            logger.info(
                "event=%s Authorization=Bearer bearer-canary token=token-canary padding=%s",
                index,
                "x" * 40,
            )
        for handler in logger.handlers:
            handler.flush()
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    files = sorted(tmp_path.glob("desktop.log*"))
    assert 1 <= len(files) <= 3
    combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert "bearer-canary" not in combined
    assert "token-canary" not in combined
    assert "[REDACTED]" in combined


def test_retry_policy_applies_exponential_backoff_and_attempt_cap() -> None:
    now = [100.0]
    waits: list[float] = []
    attempts: list[int] = []

    def operation(attempt: int) -> None:
        attempts.append(attempt)
        raise OSError("temporary")

    def wait(delay: float) -> bool:
        waits.append(delay)
        now[0] += delay
        return False

    policy = RetryPolicy(
        max_attempts=4,
        initial_delay=0.25,
        multiplier=2.0,
        max_delay=0.75,
        timeout=10.0,
    )

    with pytest.raises(RetryExhaustedError) as caught:
        policy.run(operation, clock=lambda: now[0], wait=wait)

    assert attempts == [1, 2, 3, 4]
    assert waits == [0.25, 0.5, 0.75]
    assert caught.value.attempts == 4


def test_retry_policy_obeys_deadline_and_cancellable_wait() -> None:
    now = [0.0]
    waits: list[float] = []

    def fail(_attempt: int) -> None:
        raise OSError("temporary")

    def advance(delay: float) -> bool:
        waits.append(delay)
        now[0] += delay
        return False

    deadline_policy = RetryPolicy(
        max_attempts=5,
        initial_delay=0.4,
        multiplier=2.0,
        max_delay=2.0,
        timeout=0.5,
    )
    with pytest.raises(RetryExhaustedError):
        deadline_policy.run(fail, clock=lambda: now[0], wait=advance)
    assert waits == [0.4, pytest.approx(0.1)]

    cancelled_policy = RetryPolicy(
        max_attempts=4,
        initial_delay=0.2,
        multiplier=2.0,
        max_delay=1.0,
        timeout=5.0,
    )
    with pytest.raises(RetryCancelledError):
        cancelled_policy.run(fail, wait=lambda _delay: True)


def test_configure_rotating_logger_reuses_handler_without_duplicates(
    tmp_path: Path,
) -> None:
    first = configure_rotating_logger(
        tmp_path,
        logger_name="qqdigest-test-reuse",
        filename="runtime.log",
    )
    second = configure_rotating_logger(
        tmp_path,
        logger_name="qqdigest-test-reuse",
        filename="runtime.log",
    )
    try:
        assert first is second
        assert len(first.handlers) == 1
        assert isinstance(first.handlers[0], logging.Handler)
    finally:
        for handler in list(first.handlers):
            handler.close()
            first.removeHandler(handler)
