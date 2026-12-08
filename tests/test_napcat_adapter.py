"""NapCat configuration, WebUI authentication, and login-state adaptation."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from qq_digest.desktop.napcat import (
    QUICK_LOGIN_PROBE_BUDGET,
    NapCatAPIError,
    NapCatConfigWriter,
    NapCatLaunchPlan,
    NapCatLoginAdapter,
    NapCatLoginSnapshot,
    NapCatWebUIClient,
)


def _json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_config_writer_creates_atomic_loopback_configs(tmp_path: Path) -> None:
    work_dir = tmp_path / "state"
    writer = NapCatConfigWriter(work_dir)

    files = writer.write(
        webui_port=42123,
        webui_token="web-secret-abcdefghijklmnopqrstuvwxyz",
        onebot_url="ws://127.0.0.1:43123/",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        uin="123456789",
    )

    assert files.config_dir == work_dir / "config"
    assert files.napcat == files.config_dir / "napcat.json"
    assert files.webui == files.config_dir / "webui.json"
    assert files.onebot_default == files.config_dir / "onebot11.json"
    assert files.onebot_account == files.config_dir / "onebot11_123456789.json"
    assert {path.name for path in work_dir.iterdir()} == {
        "cache",
        "config",
        "logs",
        "plugins",
    }
    assert not list(work_dir.rglob("*.tmp"))

    webui = _json(files.webui)
    assert webui["host"] == "127.0.0.1"
    assert webui["port"] == 42123
    assert webui["token"] == "web-secret-abcdefghijklmnopqrstuvwxyz"
    assert webui["disableWebUI"] is False
    assert webui["accessControlMode"] == "none"
    assert webui["enableXForwardedFor"] is False
    assert webui["enable2FA"] is False
    assert webui["autoLoginAccount"] == "123456789"

    onebot = _json(files.onebot_default)
    clients = onebot["network"]["websocketClients"]
    assert clients == [
        {
            "name": "qq-digest",
            "enable": True,
            "url": "ws://127.0.0.1:43123/",
            "messagePostFormat": "array",
            "reportSelfMessage": False,
            "reconnectInterval": 5000,
            "token": "onebot-secret-abcdefghijklmnopqrstuvwxyz",
            "debug": False,
            "heartInterval": 30000,
            "verifyCertificate": True,
        }
    ]
    assert files.onebot_default.read_bytes() == files.onebot_account.read_bytes()

    first = files.webui.read_bytes()
    writer.write(
        webui_port=42123,
        webui_token="web-secret-abcdefghijklmnopqrstuvwxyz",
        onebot_url="ws://127.0.0.1:43123/",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        uin="123456789",
    )
    assert files.webui.read_bytes() == first


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"webui_port": 0}, "端口"),
        ({"onebot_url": "ws://192.168.1.2:8082/"}, "回环"),
        ({"onebot_url": "http://127.0.0.1:8082/"}, "WebSocket"),
        ({"uin": "abc"}, "QQ"),
        ({"webui_token": "short"}, "凭据"),
    ],
)
def test_config_writer_rejects_unsafe_values(
    tmp_path: Path, kwargs: dict[str, Any], match: str
) -> None:
    values: dict[str, Any] = {
        "webui_port": 42123,
        "webui_token": "web-secret-abcdefghijklmnopqrstuvwxyz",
        "onebot_url": "ws://127.0.0.1:43123/",
        "onebot_token": "onebot-secret-abcdefghijklmnopqrstuvwxyz",
        "uin": "123456789",
    }
    values.update(kwargs)
    with pytest.raises(ValueError, match=match):
        NapCatConfigWriter(tmp_path / "state").write(**values)


def _release_tree(tmp_path: Path) -> tuple[Path, Path]:
    release = tmp_path / "NapCat"
    release.mkdir()
    for name in (
        "NapCatWinBootMain.exe",
        "NapCatWinBootHook.dll",
        "napcat.mjs",
        "qqnt.json",
    ):
        (release / name).write_bytes(b"fixture")
    qq = tmp_path / "QQ" / "QQ.exe"
    qq.parent.mkdir()
    qq.write_bytes(b"fixture")
    return release, qq


def test_launch_plan_uses_release_loader_and_safe_environment(tmp_path: Path) -> None:
    release, qq = _release_tree(tmp_path)
    plan = NapCatLaunchPlan.create(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        webui_port=42123,
        webui_token="web-secret-abcdefghijklmnopqrstuvwxyz",
        uin="123456789",
    )

    assert plan.executable == release / "NapCatWinBootMain.exe"
    assert plan.cwd == release
    assert plan.argv == (
        str(qq),
        str(release / "NapCatWinBootHook.dll"),
        "-q",
        "123456789",
    )
    assert plan.environment == {
        "NAPCAT_PATCH_PACKAGE": str(release / "qqnt.json"),
        "NAPCAT_LOAD_PATH": str(tmp_path / "state" / "loadNapCat.js"),
        "NAPCAT_WORKDIR": str(tmp_path / "state"),
        "NAPCAT_WEBUI_SECRET_KEY": "web-secret-abcdefghijklmnopqrstuvwxyz",
        "NAPCAT_WEBUI_PREFERRED_PORT": "42123",
        "NAPCAT_QUICK_ACCOUNT": "123456789",
    }
    text = repr(plan)
    assert "web-secret" not in text
    assert "NAPCAT_WEBUI_SECRET_KEY" not in text


def test_webui_client_hashes_login_and_reauthenticates_once() -> None:
    token = "web-secret-abcdefghijklmnopqrstuvwxyz"
    login_count = 0
    status_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_count, status_count
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/api/auth/login":
            login_count += 1
            payload = json.loads(request.content)
            assert payload == {
                "hash": hashlib.sha256(f"{token}.napcat".encode()).hexdigest()
            }
            assert request.headers.get("Authorization") is None
            return httpx.Response(
                200,
                json={"code": 0, "message": "success", "data": {"Credential": f"credential-{login_count}"}},
            )
        if request.url.path == "/api/QQLogin/CheckLoginStatus":
            status_count += 1
            if status_count == 1:
                assert request.headers["Authorization"] == "Bearer credential-1"
                return httpx.Response(
                    200,
                    json={"code": -1, "message": "Unauthorized"},
                )
            assert request.headers["Authorization"] == "Bearer credential-2"
            return httpx.Response(
                200,
                json={"code": 0, "message": "success", "data": {"isLogin": False}},
            )
        raise AssertionError(request.url)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as raw_client:
        client = NapCatWebUIClient(42123, token, client=raw_client)
        result = client.request("/api/QQLogin/CheckLoginStatus")

    assert result == {"isLogin": False}
    assert login_count == 2
    assert status_count == 2
    assert token not in repr(client)


def test_webui_client_rejects_http_200_business_error_and_bad_envelope() -> None:
    responses = iter(
        [
            {"code": 0, "data": {"Credential": "credential"}, "message": "success"},
            {"code": -1, "message": "login failed: token=hidden"},
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    with httpx.Client(transport=httpx.MockTransport(handler)) as raw_client:
        client = NapCatWebUIClient(
            42123,
            "web-secret-abcdefghijklmnopqrstuvwxyz",
            client=raw_client,
        )
        with pytest.raises(NapCatAPIError) as error:
            client.request("/api/QQLogin/GetQQLoginInfo")
    assert "hidden" not in str(error.value)
    assert "token" not in str(error.value).lower()

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json=["not", "an", "envelope"])
        )
    ) as raw_client:
        client = NapCatWebUIClient(
            42123,
            "web-secret-abcdefghijklmnopqrstuvwxyz",
            client=raw_client,
        )
        with pytest.raises(NapCatAPIError, match="响应格式"):
            client.login()


def test_webui_discovery_only_talks_to_ports_that_are_actually_listening() -> None:
    # Every HTTP attempt against a silent port costs the full request timeout, and
    # the fallback range is 101 ports wide.  A sweep that pays that price outlives
    # NapCat's own start-up, which is how the WebUI ends up declared unreachable
    # while it is booting perfectly well.
    token = "web-secret-abcdefghijklmnopqrstuvwxyz"
    listening_port = 42130
    contacted: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        contacted.append(request.url.port or 0)
        return httpx.Response(
            200,
            json={"code": 0, "message": "success", "data": {"Credential": "credential"}},
        )

    clients: list[httpx.Client] = []

    def client_factory(_port: int) -> httpx.Client:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        clients.append(client)
        return client

    try:
        found = NapCatWebUIClient.discover(
            42123,
            token,
            client_factory=client_factory,
            is_listening=lambda port: port == listening_port,
        )
        assert found.port == listening_port
        assert contacted == [listening_port]
    finally:
        for client in clients:
            client.close()


def test_webui_discovery_reports_nothing_found_when_every_port_is_silent() -> None:
    with pytest.raises(NapCatAPIError, match="未找到可信的 NapCat WebUI"):
        NapCatWebUIClient.discover(
            42123,
            "web-secret-abcdefghijklmnopqrstuvwxyz",
            client_factory=lambda _port: pytest.fail("silent port must not be dialled"),
            is_listening=lambda _port: False,
        )


class _FakeWebUI:
    def __init__(self, responses: dict[str, list[Any]]) -> None:
        self.responses = {key: list(value) for key, value in responses.items()}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, payload))
        queue = self.responses.get(path)
        if not queue:
            raise AssertionError(f"unexpected call: {path}")
        value = queue.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def test_login_adapter_attempts_quick_login_once_then_falls_back_to_qr() -> None:
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {"isLogin": False, "isOffline": False},
                {"isLogin": False, "isOffline": False},
            ],
            "/api/QQLogin/GetQuickLoginListNew": [
                [{"uin": "123456789", "nick": "Test"}]
            ],
            "/api/QQLogin/SetQuickLogin": [NapCatAPIError("快速登录失败")],
            "/api/QQLogin/RefreshQRcode": [None],
            "/api/QQLogin/GetQQLoginQrcode": [
                {"qrcode": "https://ssl.ptlogin2.qq.com/ptqrshow?k=secret"}
            ],
        }
    )
    adapter = NapCatLoginAdapter(fake, target_uin="123456789")

    first = adapter.poll()
    second = adapter.poll()

    assert first.state == "qr_required"
    assert first.qr_code == "https://ssl.ptlogin2.qq.com/ptqrshow?k=secret"
    assert second.state == "qr_required"
    paths = [call[0] for call in fake.calls]
    assert paths.count("/api/QQLogin/SetQuickLogin") == 1
    assert paths.count("/api/QQLogin/RefreshQRcode") == 1
    assert "secret" not in repr(first)
    assert "secret" not in repr(adapter)


def test_login_adapter_follows_the_login_code_napcat_rotates() -> None:
    """NapCat replaces the login code every couple of minutes.

    Pinning the first one leaves an expired image on screen: the phone still
    shows an authorisation prompt, it just lands on a session NapCat already
    discarded, so the desktop never leaves 等待扫码.
    """
    first = "https://txz.qq.com/p?k=firstkey&f=1600001604"
    second = "https://txz.qq.com/p?k=secondkey&f=1600001604"
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {"isLogin": False, "isOffline": False, "qrcodeurl": first},
                {"isLogin": False, "isOffline": False, "qrcodeurl": first},
                {"isLogin": False, "isOffline": False, "qrcodeurl": second},
            ],
        }
    )
    adapter = NapCatLoginAdapter(fake, target_uin=None)

    one, two, three = adapter.poll(), adapter.poll(), adapter.poll()

    assert [one.state, two.state, three.state] == ["qr_required"] * 3
    assert one.qr_code == two.qr_code
    assert three.qr_code not in (None, one.qr_code)
    # The status poll already carries the live code, so following the rotation
    # must not cost an extra round trip.
    assert [call[0] for call in fake.calls] == ["/api/QQLogin/CheckLoginStatus"] * 3


def test_login_adapter_waits_for_the_quick_login_list_to_appear() -> None:
    """NapCat publishes the quick-login list seconds after its WebUI binds.

    The first poll lands inside that window, so deciding on one empty sample
    discards a login that needs no QR at all and strands the user on a code.
    """
    link = "https://txz.qq.com/p?k=waitingkey&f=1600001604"
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {"isLogin": False, "isOffline": False, "qrcodeurl": link},
                {"isLogin": False, "isOffline": False, "qrcodeurl": link},
                {"isLogin": False, "isOffline": False, "qrcodeurl": link},
            ],
            "/api/QQLogin/GetQuickLoginListNew": [[], [{"uin": "123456789"}]],
            "/api/QQLogin/SetQuickLogin": [None],
        }
    )
    adapter = NapCatLoginAdapter(fake, target_uin="123456789")

    first, second, third = adapter.poll(), adapter.poll(), adapter.poll()

    assert first.state == "qr_required"
    assert second.state == "quick_login"
    # Once issued it must not be issued again, and the list must stop being
    # polled, or every later poll re-triggers a login already under way.
    assert third.state == "qr_required"
    paths = [call[0] for call in fake.calls]
    assert paths.count("/api/QQLogin/SetQuickLogin") == 1
    assert paths.count("/api/QQLogin/GetQuickLoginListNew") == 2


def test_login_adapter_gives_up_on_quick_login_after_a_bounded_wait() -> None:
    # An account that never appears must not be probed forever; the code is the
    # fallback and it needs the polls.
    link = "https://txz.qq.com/p?k=neverquick&f=1600001604"
    polls = QUICK_LOGIN_PROBE_BUDGET + 3
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {"isLogin": False, "isOffline": False, "qrcodeurl": link}
            ]
            * polls,
            "/api/QQLogin/GetQuickLoginListNew": [[]] * polls,
        }
    )
    adapter = NapCatLoginAdapter(fake, target_uin="123456789")

    for _ in range(polls):
        assert adapter.poll().state == "qr_required"

    paths = [call[0] for call in fake.calls]
    assert paths.count("/api/QQLogin/GetQuickLoginListNew") == QUICK_LOGIN_PROBE_BUDGET


def test_login_adapter_renders_the_deep_link_ntqq_returns_as_a_qr_image() -> None:
    # QQ 9.9.32 answers GetQQLoginQrcode with the deep link that belongs inside
    # the QR image; NapCat's own WebUI draws it client-side.  The desktop shell
    # only knows how to display images, so the sidecar has to rasterise it.
    payload = "https://txz.qq.com/p?k=NO29zfN2qvNjyl8*acIdZrGTVg8db9qv&f=1600001604"
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [{"isLogin": False, "isOffline": False}],
            "/api/QQLogin/RefreshQRcode": [None],
            "/api/QQLogin/GetQQLoginQrcode": [{"qrcode": payload}],
        }
    )

    snapshot = NapCatLoginAdapter(fake, target_uin=None).poll()

    assert snapshot.state == "qr_required"
    assert snapshot.qr_code is not None
    assert snapshot.qr_code.startswith("data:image/png;base64,")
    # The deep link carries a single-use login key, so it must not survive into
    # the rendered payload's surroundings or any repr the protocol may log.
    assert payload not in snapshot.qr_code
    assert "NO29zfN2qvNjyl8" not in repr(snapshot)

    decoded = base64.b64decode(snapshot.qr_code.split(",", 1)[1], validate=True)
    assert decoded.startswith(b"\x89PNG\r\n\x1a\n")


def test_login_adapter_rejects_a_qr_deep_link_from_an_untrusted_host() -> None:
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [{"isLogin": False, "isOffline": False}],
            "/api/QQLogin/RefreshQRcode": [None],
            "/api/QQLogin/GetQQLoginQrcode": [
                {"qrcode": "https://txz.qq.com.evil.example/p?k=stolen"}
            ],
        }
    )

    snapshot = NapCatLoginAdapter(fake, target_uin=None).poll()

    assert snapshot.state == "error"
    assert snapshot.error == "NapCat 二维码来源无效"


def test_login_adapter_maps_online_offline_and_login_info() -> None:
    online = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {"isLogin": True, "isOffline": False}
            ],
            "/api/QQLogin/GetQQLoginInfo": [
                {
                    "uin": "123456789",
                    "nick": "测试账号",
                    "online": True,
                    "avatarUrl": "https://q1.qlogo.cn/g?b=qq&nk=123456789&s=100",
                }
            ],
        }
    )
    snapshot = NapCatLoginAdapter(online, target_uin="123456789").poll()
    assert snapshot.to_dict() == {
        "state": "online",
        "online": True,
        "offline": False,
        "self_id": "123456789",
        "nickname": "测试账号",
        "avatar_url": "https://q1.qlogo.cn/g?b=qq&nk=123456789&s=100",
        "qr_code": None,
        "error": None,
    }

    offline = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {
                    "isLogin": False,
                    "isOffline": True,
                    "loginError": "network disconnected",
                }
            ]
        }
    )
    snapshot = NapCatLoginAdapter(offline, target_uin="123456789").poll()
    assert snapshot.state == "offline"
    assert snapshot.online is False
    assert snapshot.offline is True
    assert snapshot.error == "network disconnected"


def test_login_adapter_rejects_unsafe_qr_and_snapshot_repr_is_safe() -> None:
    fake = _FakeWebUI(
        {
            "/api/QQLogin/CheckLoginStatus": [
                {"isLogin": False, "isOffline": False}
            ],
            "/api/QQLogin/GetQuickLoginListNew": [[]],
            "/api/QQLogin/RefreshQRcode": [None],
            "/api/QQLogin/GetQQLoginQrcode": [
                {"qrcode": "javascript:alert(document.domain)"}
            ],
        }
    )
    snapshot = NapCatLoginAdapter(fake, target_uin="123456789").poll()
    assert snapshot.state == "error"
    assert snapshot.qr_code is None
    assert "javascript" not in (snapshot.error or "").lower()

    safe = NapCatLoginSnapshot(
        state="qr_required",
        qr_code="https://ssl.ptlogin2.qq.com/ptqrshow?token=secret",
    )
    assert "secret" not in repr(safe)
    assert "token" not in repr(safe).lower()
