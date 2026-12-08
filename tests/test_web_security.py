"""本机 Web 控制台的静态资源、会话、CSRF 与浏览器边界测试。"""

from __future__ import annotations

import http.client
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from qq_digest.config import AppConfig
from qq_digest.schedule import ScheduleConfig, to_api_payload
from qq_digest.web import start_web_server
from qq_digest.web_security import WebSecurityState

ROOT = Path(__file__).resolve().parent.parent
STATIC_ROOT = ROOT / "qq_digest" / "static" / "web"


class FakeRunner:
    def snapshot(self) -> dict[str, Any]:
        return {
            "last_run": None,
            "last_skipped_at": None,
            "last_skipped_reason": None,
            "job": {"state": "idle", "message": "就绪"},
        }

    def trigger_async(self, **_kwargs: Any) -> dict[str, bool]:
        return {"ok": True}


class FakeScheduler:
    def __init__(self) -> None:
        self.config = ScheduleConfig()

    def snapshot(self) -> dict[str, Any]:
        return {
            "config": to_api_payload(self.config),
            "running": True,
            "next_run_at": None,
            "next_run_text": "未启用",
            "config_errors": {},
        }

    def apply(self, schedule: ScheduleConfig) -> None:
        self.config = schedule


def _server(tmp_path: Path, *, host: str = "127.0.0.1") -> Any:
    cfg = AppConfig(qq_uin="123456789")
    cfg.web.host = host
    cfg.web.port = 0
    config_path = tmp_path / "config.yaml"
    config_path.write_text("qq_uin: '123456789'\n", encoding="utf-8")
    return start_web_server(
        cfg,
        open_browser=False,
        background=True,
        runner=FakeRunner(),
        scheduler=FakeScheduler(),
        config_path=config_path,
    )


def _request(
    server: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    host, port = server.server_address
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request_headers = dict(headers or {})
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json")
    connection = http.client.HTTPConnection(host, port, timeout=5)
    try:
        connection.request(
            method, path, body=body, headers=request_headers
        )
        response = connection.getresponse()
        return (
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read(),
        )
    finally:
        connection.close()


def _bootstrap(server: Any) -> tuple[str, str]:
    parsed = urlparse(server.bootstrap_url)
    status, headers, body = _request(
        server,
        "GET",
        parsed.path + "?" + parsed.query,
    )
    assert status == 303, body
    assert headers["location"] == "/"
    set_cookie = headers["set-cookie"]
    assert "HttpOnly" in set_cookie
    assert "SameSite=Strict" in set_cookie
    assert "Path=/" in set_cookie
    cookie = set_cookie.split(";", 1)[0]

    status, _, index = _request(server, "GET", "/", headers={"Cookie": cookie})
    assert status == 200
    match = re.search(
        rb'<meta name="qqdigest-csrf" content="([A-Za-z0-9_-]+)"', index
    )
    assert match, index[:500]
    return cookie, match.group(1).decode("ascii")


def test_web_assets_are_external_and_shared() -> None:
    index = (STATIC_ROOT / "index.html").read_text(encoding="utf-8")
    css = (STATIC_ROOT / "app.css").read_text(encoding="utf-8")
    javascript = (STATIC_ROOT / "app.js").read_text(encoding="utf-8")
    web_module = (ROOT / "qq_digest" / "web.py").read_text(encoding="utf-8")

    assert '<link rel="stylesheet" href="/assets/app.css"' in index
    assert '<script src="/assets/app.js" defer></script>' in index
    assert '<meta name="qqdigest-csrf" content="__QQDIGEST_CSRF__"' in index
    assert "<style" not in index
    assert "<script>" not in index
    assert re.search(r"\sstyle=", index, flags=re.IGNORECASE) is None
    assert ":root" in css
    assert "X-CSRF-Token" in javascript
    assert "INDEX_HTML = r" not in web_module


def test_unauthenticated_requests_are_rejected_and_bootstrap_is_one_time(
    tmp_path: Path,
) -> None:
    server = _server(tmp_path)
    try:
        status, headers, body = _request(server, "GET", "/api/schedule")
        assert status == 401
        assert headers["cache-control"] == "no-store"
        assert json.loads(body)["error"] == "未认证"

        bootstrap = urlparse(server.bootstrap_url)
        status, headers, _ = _request(
            server, "GET", bootstrap.path + "?" + bootstrap.query
        )
        assert status == 303
        assert bootstrap.query not in headers["location"]

        status, _, body = _request(
            server, "GET", bootstrap.path + "?" + bootstrap.query
        )
        assert status == 410
        assert json.loads(body)["error"] == "引导链接已失效"
    finally:
        server.shutdown()
        server.server_close()


def test_authenticated_index_and_assets_have_strict_security_headers(
    tmp_path: Path,
) -> None:
    server = _server(tmp_path)
    try:
        cookie, _ = _bootstrap(server)
        for path, content_type in (
            ("/", "text/html"),
            ("/assets/app.css", "text/css"),
            ("/assets/app.js", "text/javascript"),
        ):
            status, headers, body = _request(
                server, "GET", path, headers={"Cookie": cookie}
            )
            assert status == 200, body
            assert headers["content-type"].startswith(content_type)
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["referrer-policy"] == "no-referrer"
            assert headers["cross-origin-resource-policy"] == "same-origin"
            assert headers["cache-control"] == "no-store"
            csp = headers["content-security-policy"]
            assert "default-src 'none'" in csp
            assert "script-src 'self'" in csp
            assert "style-src 'self'" in csp
            assert "'unsafe-inline'" not in csp
            assert "frame-ancestors 'none'" in csp
    finally:
        server.shutdown()
        server.server_close()


def test_host_origin_and_csrf_are_all_required_for_mutation(tmp_path: Path) -> None:
    server = _server(tmp_path)
    try:
        cookie, csrf = _bootstrap(server)

        status, _, _ = _request(
            server,
            "GET",
            "/api/schedule",
            headers={"Cookie": cookie, "Host": "attacker.example"},
        )
        assert status == 400

        base_headers = {"Cookie": cookie, "Origin": server.origin}
        status, _, body = _request(
            server,
            "PUT",
            "/api/schedule",
            headers=base_headers,
            payload={"enabled": True},
        )
        assert status == 403
        assert json.loads(body)["error"] == "CSRF 校验失败"

        status, _, body = _request(
            server,
            "PUT",
            "/api/schedule",
            headers={
                "Cookie": cookie,
                "Origin": "http://attacker.example",
                "X-CSRF-Token": csrf,
            },
            payload={"enabled": True},
        )
        assert status == 403
        assert json.loads(body)["error"] == "Origin 校验失败"

        status, _, body = _request(
            server,
            "PUT",
            "/api/schedule",
            headers={**base_headers, "X-CSRF-Token": csrf},
            payload={"enabled": True},
        )
        assert status == 200, body
    finally:
        server.shutdown()
        server.server_close()


def test_non_loopback_web_binding_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="127.0.0.1"):
        _server(tmp_path, host="0.0.0.0")


def test_security_state_rejects_duplicate_headers_and_ambiguous_session() -> None:
    security = WebSecurityState("127.0.0.1", 45123)
    token = parse_qs(urlparse(security.bootstrap_url).query)["token"][0]
    assert security.consume_bootstrap(token) is True
    cookie = security.session_cookie.split(";", 1)[0]

    assert security.valid_host([security.expected_host]) is True
    assert security.valid_origin([security.origin]) is True
    assert security.valid_csrf([security.csrf_token]) is True
    assert security.valid_session([cookie]) is True

    assert security.valid_host([]) is False
    assert security.valid_host([security.expected_host, security.expected_host]) is False
    assert security.valid_origin([]) is False
    assert security.valid_origin([security.origin, security.origin]) is False
    assert security.valid_origin(["null"]) is False
    assert security.valid_csrf([]) is False
    assert security.valid_csrf([security.csrf_token, security.csrf_token]) is False
    assert security.valid_session([]) is False
    assert security.valid_session([cookie, cookie]) is False
    assert security.valid_session([f"{cookie}; {cookie}"]) is False
    assert security.valid_session(["qqdigest_session=forged"]) is False


def test_bootstrap_query_is_exact_and_post_digest_uses_same_csrf_boundary(
    tmp_path: Path,
) -> None:
    server = _server(tmp_path)
    try:
        parsed = urlparse(server.bootstrap_url)
        token = parse_qs(parsed.query)["token"][0]
        for query in (
            "",
            "token=",
            f"token={token}&token={token}",
            f"token={token}&next=%2F",
            f"next=%2F&token={token}",
        ):
            suffix = f"?{query}" if query else ""
            status, _, body = _request(server, "GET", parsed.path + suffix)
            assert status == 410
            assert json.loads(body)["error"] == "引导链接已失效"

        status, _, _ = _request(
            server,
            "GET",
            parsed.path + "?" + parsed.query,
            headers={"Host": "attacker.example"},
        )
        assert status == 400

        cookie, csrf = _bootstrap(server)
        status, _, _ = _request(
            server,
            "POST",
            "/api/digest",
            headers={"Cookie": cookie, "Origin": server.origin},
        )
        assert status == 403
        status, _, body = _request(
            server,
            "POST",
            "/api/digest",
            headers={
                "Cookie": cookie,
                "Origin": server.origin,
                "X-CSRF-Token": csrf,
            },
        )
        assert status == 202
        assert json.loads(body) == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()
