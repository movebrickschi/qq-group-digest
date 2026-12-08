"""Security boundary for the loopback-only Web console."""

from __future__ import annotations

import hmac
import secrets
import threading
from http.cookies import CookieError, SimpleCookie
from urllib.parse import quote

BOOTSTRAP_PATH = "/__qqdigest_bootstrap"
SESSION_COOKIE_NAME = "qqdigest_session"

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "base-uri 'none'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'none'; "
    "img-src 'self' data:; "
    "style-src 'self'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'"
)

SECURITY_RESPONSE_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    ),
}


class WebSecurityState:
    """Own the one-time bootstrap, browser session, and CSRF secrets.

    Secrets are process-local and never persisted. A valid bootstrap request enables
    exactly one session cookie; subsequent uses of the bootstrap URL are rejected.
    """

    def __init__(self, host: str, port: int) -> None:
        self.expected_host = f"{host}:{port}"
        self.origin = f"http://{self.expected_host}"
        self._bootstrap_token = secrets.token_urlsafe(32)
        self._session_token = secrets.token_urlsafe(32)
        self.csrf_token = secrets.token_urlsafe(32)
        self._bootstrap_consumed = False
        self._session_active = False
        self._lock = threading.Lock()

    @property
    def bootstrap_url(self) -> str:
        token = quote(self._bootstrap_token, safe="")
        return f"{self.origin}{BOOTSTRAP_PATH}?token={token}"

    @property
    def session_cookie(self) -> str:
        return (
            f"{SESSION_COOKIE_NAME}={self._session_token}; "
            "HttpOnly; SameSite=Strict; Path=/"
        )

    def consume_bootstrap(self, candidate: str) -> bool:
        """Consume the bootstrap token atomically if it is still valid."""
        with self._lock:
            if self._bootstrap_consumed:
                return False
            if not hmac.compare_digest(candidate, self._bootstrap_token):
                return False
            self._bootstrap_consumed = True
            self._session_active = True
            return True

    def valid_host(self, values: list[str]) -> bool:
        """Accept exactly one Host header matching the bound loopback endpoint."""
        return len(values) == 1 and values[0] == self.expected_host

    def valid_origin(self, values: list[str]) -> bool:
        """Accept exactly one same-origin Origin header."""
        return len(values) == 1 and values[0] == self.origin

    def valid_csrf(self, values: list[str]) -> bool:
        """Compare a single CSRF header without token-dependent timing."""
        return len(values) == 1 and hmac.compare_digest(
            values[0], self.csrf_token
        )

    def valid_session(self, cookie_headers: list[str]) -> bool:
        """Parse and validate one unambiguous HttpOnly session cookie."""
        if len(cookie_headers) != 1:
            return False
        raw_cookie = cookie_headers[0]
        occurrences = 0
        for part in raw_cookie.split(";"):
            name, separator, _ = part.strip().partition("=")
            if separator and name == SESSION_COOKIE_NAME:
                occurrences += 1
        if occurrences != 1:
            return False

        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except CookieError:
            return False
        morsel = cookie.get(SESSION_COOKIE_NAME)
        if morsel is None:
            return False

        with self._lock:
            active = self._session_active
        return active and hmac.compare_digest(
            morsel.value, self._session_token
        )
