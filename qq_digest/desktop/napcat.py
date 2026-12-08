"""Safe integration primitives for an unmodified NapCat distribution.

This module deliberately separates configuration and HTTP adaptation from process
creation.  The Windows process supervisor owns process creation in a later layer.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import os
import re
import secrets
import socket
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit

import httpx
import segno

_WEBUI_MAX_RESPONSE = 1024 * 1024
_QR_MAX_ENCODED = 768 * 1024
# Older builds answer with an image endpoint; QQ 9.9.32 answers with the login
# deep link that has to be drawn into a QR image before the shell can show it.
_QR_IMAGE_DOMAIN = "ptlogin2.qq.com"
_QR_PAYLOAD_DOMAIN = "txz.qq.com"
_TOKEN_MIN_LENGTH = 24
_QQNT_MANIFEST_MAX_BYTES = 64 * 1024
# NapCat publishes its quick-login list a few seconds after the WebUI binds, and
# the first poll lands inside that window.  At the supervisor's 0.75s interval
# this waits about fifteen seconds before settling for the login code.
QUICK_LOGIN_PROBE_BUDGET = 20
_UIN_PATTERN = re.compile(r"^[1-9][0-9]{4,19}$")
_SENSITIVE_TEXT = re.compile(
    r"(?i)(authorization|bearer|credential|cookie|token|secret|password|qrcode|qr[_-]?code)"
)
_ALLOWED_API_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/auth/check",
        "/api/auth/logout",
        "/api/QQLogin/CheckLoginStatus",
        "/api/QQLogin/GetQQLoginQrcode",
        "/api/QQLogin/RefreshQRcode",
        "/api/QQLogin/GetQuickLoginList",
        "/api/QQLogin/GetQuickLoginListNew",
        "/api/QQLogin/SetQuickLogin",
        "/api/QQLogin/GetQQLoginInfo",
        "/api/QQLogin/GetQuickLoginQQ",
        "/api/QQLogin/SetQuickLoginQQ",
        "/api/QQLogin/RestartNapCat",
    }
)


class NapCatError(RuntimeError):
    """Base exception whose messages are safe to cross the desktop protocol."""


class NapCatAPIError(NapCatError):
    """NapCat WebUI returned an invalid response or a business failure."""


class NapCatAuthenticationError(NapCatAPIError):
    """NapCat WebUI rejected or expired the current credential."""


class _WebUIRequester(Protocol):
    def request(
        self, path: str, payload: dict[str, Any] | None = None
    ) -> Any: ...


def _loopback_port_is_open(port: int, timeout: float = 0.05) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(timeout)
            return probe.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def generate_napcat_secret() -> str:
    """Return a high-entropy URL-safe per-session credential."""
    return secrets.token_urlsafe(32)


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("NapCat 端口必须在 1 到 65535 之间")
    return port


def _validate_token(value: str) -> str:
    if not isinstance(value, str) or len(value) < _TOKEN_MIN_LENGTH:
        raise ValueError("NapCat 凭据长度不足")
    if any(ord(character) < 33 or ord(character) > 126 for character in value):
        raise ValueError("NapCat 凭据必须使用可打印 ASCII 字符")
    return value


def _validate_uin(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _UIN_PATTERN.fullmatch(value):
        raise ValueError("QQ 号格式无效")
    return value


def _validate_loopback_ws(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError("OneBot WebSocket URL 无效")
    parsed = urlsplit(url)
    if parsed.scheme != "ws":
        raise ValueError("OneBot 必须使用本机 WebSocket 地址")
    if parsed.hostname != "127.0.0.1":
        raise ValueError("OneBot WebSocket 必须绑定回环地址")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("OneBot WebSocket 端口无效") from exc
    if port is None:
        raise ValueError("OneBot WebSocket 缺少端口")
    _validate_port(port)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("OneBot WebSocket URL 包含不安全字段")
    if parsed.path not in {"", "/"}:
        raise ValueError("OneBot WebSocket URL 路径无效")
    return f"ws://127.0.0.1:{port}/"


def _ensure_directory(path: Path) -> None:
    if path.is_symlink():
        raise NapCatError("NapCat 工作目录不能是符号链接")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise NapCatError("NapCat 工作目录无效")


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise NapCatError("NapCat 配置目标不是普通文件")
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    temporary = path.with_name(f".{path.name}.qqdigest-{uuid.uuid4().hex}.tmp")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        descriptor = os.open(temporary, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            # Windows ACLs remain inherited from the per-user LocalAppData tree.
            pass
    except OSError as exc:
        raise NapCatError("无法原子写入 NapCat 配置") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


@dataclass(frozen=True)
class NapCatConfigFiles:
    config_dir: Path
    napcat: Path
    webui: Path
    onebot_default: Path
    onebot_account: Path | None


class NapCatConfigWriter:
    """Write only NapCat's documented configuration files into LocalAppData."""

    def __init__(self, work_dir: Path) -> None:
        candidate = Path(work_dir)
        if not candidate.is_absolute():
            raise ValueError("NapCat 工作目录必须是绝对路径")
        self.work_dir = candidate

    def write(
        self,
        *,
        webui_port: int,
        webui_token: str,
        onebot_url: str,
        onebot_token: str,
        uin: str | None = None,
    ) -> NapCatConfigFiles:
        webui_port = _validate_port(webui_port)
        webui_token = _validate_token(webui_token)
        onebot_token = _validate_token(onebot_token)
        onebot_url = _validate_loopback_ws(onebot_url)
        uin = _validate_uin(uin)

        _ensure_directory(self.work_dir)
        for name in ("config", "logs", "cache", "plugins"):
            _ensure_directory(self.work_dir / name)
        config_dir = self.work_dir / "config"

        napcat_config: dict[str, Any] = {
            "fileLog": False,
            "consoleLog": True,
            "fileLogLevel": "info",
            "consoleLogLevel": "info",
            "packetBackend": "auto",
            "packetServer": "",
            "o3HookMode": 1,
            "bypass": {
                "hook": False,
                "window": False,
                "module": False,
                "process": False,
                "container": False,
                "js": False,
            },
        }
        webui_config: dict[str, Any] = {
            "host": "127.0.0.1",
            "port": webui_port,
            "token": webui_token,
            "loginRate": 10,
            "autoLoginAccount": uin or "",
            "disableWebUI": False,
            "accessControlMode": "none",
            "ipWhitelist": [],
            "ipBlacklist": [],
            "enableXForwardedFor": False,
            "enable2FA": False,
            "totpSecret": "",
        }
        onebot_config: dict[str, Any] = {
            "network": {
                "httpServers": [],
                "httpSseServers": [],
                "httpClients": [],
                "websocketServers": [],
                "websocketClients": [
                    {
                        "name": "qq-digest",
                        "enable": True,
                        "url": onebot_url,
                        "messagePostFormat": "array",
                        "reportSelfMessage": False,
                        "reconnectInterval": 5000,
                        "token": onebot_token,
                        "debug": False,
                        "heartInterval": 30000,
                        "verifyCertificate": True,
                    }
                ],
                "plugins": [],
            },
            "musicSignUrl": "",
            "enableLocalFile2Url": False,
            "parseMultMsg": False,
            "imageDownloadProxy": "",
            "timeout": {
                "baseTimeout": 10000,
                "uploadSpeedKBps": 256,
                "downloadSpeedKBps": 256,
                "maxTimeout": 1800000,
            },
        }

        napcat_path = config_dir / "napcat.json"
        webui_path = config_dir / "webui.json"
        onebot_default = config_dir / "onebot11.json"
        onebot_account = config_dir / f"onebot11_{uin}.json" if uin else None
        _atomic_json(napcat_path, napcat_config)
        _atomic_json(webui_path, webui_config)
        _atomic_json(onebot_default, onebot_config)
        if onebot_account is not None:
            _atomic_json(onebot_account, onebot_config)

        return NapCatConfigFiles(
            config_dir=config_dir,
            napcat=napcat_path,
            webui=webui_path,
            onebot_default=onebot_default,
            onebot_account=onebot_account,
        )

    def neutralize_ephemeral_credentials(
        self,
        *,
        uin: str | None = None,
    ) -> NapCatConfigFiles:
        """Disable WebUI/OneBot endpoints and atomically remove session secrets."""
        uin = _validate_uin(uin)
        _ensure_directory(self.work_dir)
        _ensure_directory(self.work_dir / "config")
        config_dir = self.work_dir / "config"
        napcat_path = config_dir / "napcat.json"
        webui_path = config_dir / "webui.json"
        onebot_default = config_dir / "onebot11.json"
        onebot_account = config_dir / f"onebot11_{uin}.json" if uin else None

        webui_config: dict[str, Any] = {
            "host": "127.0.0.1",
            "port": 6099,
            "token": "",
            "loginRate": 10,
            "autoLoginAccount": "",
            "disableWebUI": True,
            "accessControlMode": "none",
            "ipWhitelist": [],
            "ipBlacklist": [],
            "enableXForwardedFor": False,
            "enable2FA": False,
            "totpSecret": "",
        }
        onebot_config: dict[str, Any] = {
            "network": {
                "httpServers": [],
                "httpSseServers": [],
                "httpClients": [],
                "websocketServers": [],
                "websocketClients": [],
                "plugins": [],
            },
            "musicSignUrl": "",
            "enableLocalFile2Url": False,
            "parseMultMsg": False,
            "imageDownloadProxy": "",
            "timeout": {
                "baseTimeout": 10000,
                "uploadSpeedKBps": 256,
                "downloadSpeedKBps": 256,
                "maxTimeout": 1800000,
            },
        }
        _atomic_json(webui_path, webui_config)
        _atomic_json(onebot_default, onebot_config)
        if onebot_account is not None:
            _atomic_json(onebot_account, onebot_config)

        # This LocalAppData tree is application-owned. Neutralize any stale
        # account-specific OneBot copies from earlier sessions as well.
        for candidate in config_dir.glob("onebot11_*.json"):
            if candidate == onebot_account:
                continue
            if candidate.is_symlink() or not candidate.is_file():
                raise NapCatError("NapCat OneBot 配置目标无效")
            _atomic_json(candidate, onebot_config)

        return NapCatConfigFiles(
            config_dir=config_dir,
            napcat=napcat_path,
            webui=webui_path,
            onebot_default=onebot_default,
            onebot_account=onebot_account,
        )


@dataclass(frozen=True, repr=False)
class NapCatLaunchPlan:
    executable: Path
    argv: tuple[str, ...]
    cwd: Path
    environment: dict[str, str]

    @classmethod
    def create(
        cls,
        *,
        release_root: Path,
        qq_executable: Path,
        work_dir: Path,
        webui_port: int,
        webui_token: str,
        uin: str | None = None,
    ) -> "NapCatLaunchPlan":
        release_root = Path(release_root).resolve(strict=False)
        qq_executable = Path(qq_executable).resolve(strict=False)
        work_dir = Path(work_dir).resolve(strict=False)
        webui_port = _validate_port(webui_port)
        webui_token = _validate_token(webui_token)
        uin = _validate_uin(uin)

        if not release_root.is_dir() or release_root.is_symlink():
            raise NapCatError("NapCat 发布目录无效")
        if not qq_executable.is_file() or qq_executable.is_symlink():
            raise NapCatError("QQ.exe 路径无效")
        launcher = release_root / "NapCatWinBootMain.exe"
        hook = release_root / "NapCatWinBootHook.dll"
        main_module = release_root / "napcat.mjs"
        patch_package = release_root / "qqnt.json"
        for required in (launcher, hook, main_module, patch_package):
            if not required.is_file() or required.is_symlink():
                raise NapCatError("NapCat 发布目录缺少必要文件")

        # The hook substitutes QQ's resources\app\package.json with the patch
        # package and its entry point with the loader, both located through these
        # two variables. Upstream launcher.bat generates the loader next to the
        # release; writing it under work_dir keeps the install tree read-only.
        work_dir.mkdir(parents=True, exist_ok=True)
        loader = work_dir / "loadNapCat.js"
        loader.write_text(
            f'(async () => {{ await import("{main_module.as_uri()}"); }})();\n',
            encoding="utf-8",
        )

        argv: list[str] = [str(qq_executable), str(hook)]
        environment = {
            "NAPCAT_PATCH_PACKAGE": str(patch_package),
            "NAPCAT_LOAD_PATH": str(loader),
            "NAPCAT_WORKDIR": str(work_dir),
            "NAPCAT_WEBUI_SECRET_KEY": webui_token,
            "NAPCAT_WEBUI_PREFERRED_PORT": str(webui_port),
        }
        if uin:
            argv.extend(("-q", uin))
            environment["NAPCAT_QUICK_ACCOUNT"] = uin
        return cls(
            executable=launcher,
            argv=tuple(argv),
            cwd=release_root,
            environment=environment,
        )

    def __repr__(self) -> str:
        return (
            "NapCatLaunchPlan("
            f"executable={self.executable!r}, argv_count={len(self.argv)}, "
            f"cwd={self.cwd!r}, environment_keys={len(self.environment)})"
        )


@dataclass(frozen=True)
class NapCatTargetQQ:
    """The QQ build the vendored NapCat shell was produced against."""

    version: str | None
    build: str | None


def read_napcat_target_qq(release_root: Path) -> NapCatTargetQQ:
    """Read ``qqnt.json`` from a NapCat release root; unreadable means unknown."""
    manifest = Path(release_root) / "qqnt.json"
    try:
        if manifest.is_symlink() or not manifest.is_file():
            return NapCatTargetQQ(None, None)
        if manifest.stat().st_size > _QQNT_MANIFEST_MAX_BYTES:
            return NapCatTargetQQ(None, None)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return NapCatTargetQQ(None, None)
    if not isinstance(payload, dict):
        return NapCatTargetQQ(None, None)
    version = payload.get("version")
    build = payload.get("buildVersion")
    return NapCatTargetQQ(
        version=version if isinstance(version, str) and version else None,
        build=str(build) if isinstance(build, (str, int)) and str(build) else None,
    )


def read_qq_file_version(qq_executable: Path) -> str | None:
    """Read the Win32 fixed file version of QQ.exe; failures mean unknown."""
    if os.name != "nt":
        return None
    target = str(Path(qq_executable))
    try:
        import ctypes
        from ctypes import wintypes

        class _FixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD),
                ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD),
                ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD),
                ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        version_dll = ctypes.WinDLL("version", use_last_error=True)
        size = version_dll.GetFileVersionInfoSizeW(target, None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(target, 0, size, buffer):
            return None
        block = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version_dll.VerQueryValueW(
            buffer, "\\", ctypes.byref(block), ctypes.byref(length)
        ):
            return None
        if length.value < ctypes.sizeof(_FixedFileInfo):
            return None
        info = ctypes.cast(block, ctypes.POINTER(_FixedFileInfo)).contents
        if info.dwSignature != 0xFEEF04BD:
            return None
        return "{}.{}.{}.{}".format(
            info.dwFileVersionMS >> 16,
            info.dwFileVersionMS & 0xFFFF,
            info.dwFileVersionLS >> 16,
            info.dwFileVersionLS & 0xFFFF,
        )
    except Exception:  # noqa: BLE001 - version probing must stay non-fatal
        return None


def _version_parts(value: str | None) -> tuple[tuple[int, ...], str | None]:
    """Split ``9.9.22-40990`` or ``9.9.31.49738`` into a prefix and a build id."""
    if not value:
        return (), None
    head, _, tail = str(value).strip().partition("-")
    numbers = [item for item in head.split(".") if item.isdigit()]
    build = tail.strip() if tail.strip().isdigit() else None
    if build is None and len(numbers) >= 4:
        build = numbers[3]
        numbers = numbers[:3]
    else:
        numbers = numbers[:3]
    return tuple(int(item) for item in numbers), build


def napcat_qq_version_hint(
    release_root: Path,
    qq_executable: Path,
    *,
    target_reader: Callable[[Path], NapCatTargetQQ] = read_napcat_target_qq,
    qq_version_reader: Callable[[Path], str | None] = read_qq_file_version,
) -> str | None:
    """Name both QQ builds when the shipped patch package targets another one.

    This is only a hint appended to a real NapCat failure, never a veto: upstream
    ``launcher.bat`` boots whatever QQ the registry points at without comparing
    versions, and mismatched pairs are known to work. Return ``None`` when the
    builds agree or when either version is unreadable.
    """
    target = target_reader(Path(release_root))
    qq_version = qq_version_reader(Path(qq_executable))
    if not qq_version or (not target.version and not target.build):
        return None
    target_numbers, target_build = _version_parts(target.version)
    if target.build:
        target_build = target.build
    qq_numbers, qq_build = _version_parts(qq_version)
    if target_build and qq_build and target_build != qq_build:
        matches = False
    elif target_numbers and qq_numbers and target_numbers != qq_numbers:
        matches = False
    else:
        matches = True
    if matches:
        return None
    expected = target.version or f"构建 {target_build}"
    return (
        f"内置 NapCat 的补丁包取自 QQ {expected}，本机 QQ 是 {qq_version}，"
        "版本不一致可能是原因之一。"
    )


def _safe_error_message(message: object, fallback: str = "NapCat 请求失败") -> str:
    if not isinstance(message, str):
        return fallback
    value = " ".join(message.replace("\x00", "").split())[:240]
    if not value or _SENSITIVE_TEXT.search(value) or "://" in value:
        return fallback
    return value


class NapCatWebUIClient:
    """Strict loopback-only client for the small WebUI API subset we use."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 2.0,
    ) -> None:
        self.port = _validate_port(port)
        self._token = _validate_token(token)
        if timeout <= 0 or timeout > 30:
            raise ValueError("NapCat WebUI 超时无效")
        self._timeout = float(timeout)
        self._client = client or httpx.Client(
            timeout=self._timeout,
            follow_redirects=False,
            trust_env=False,
        )
        self._owns_client = client is None
        self._credential: str | None = None

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "NapCatWebUIClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"NapCatWebUIClient(origin={self.origin!r}, authenticated={self._credential is not None})"

    def close(self) -> None:
        self._credential = None
        if self._owns_client:
            self._client.close()

    def login(self) -> None:
        digest = hashlib.sha256(f"{self._token}.napcat".encode("utf-8")).hexdigest()
        data = self._post_envelope(
            "/api/auth/login",
            {"hash": digest},
            credential=None,
            authentication_request=True,
        )
        if not isinstance(data, dict):
            raise NapCatAPIError("NapCat 鉴权响应格式无效")
        credential = data.get("Credential")
        if (
            not isinstance(credential, str)
            or not credential
            or len(credential) > 16 * 1024
            or any(character.isspace() for character in credential)
        ):
            raise NapCatAPIError("NapCat 鉴权响应格式无效")
        self._credential = credential

    def request(
        self, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        self._validate_api_path(path)
        if self._credential is None:
            self.login()
        try:
            return self._post_envelope(path, payload or {}, credential=self._credential)
        except NapCatAuthenticationError:
            self._credential = None
            self.login()
            return self._post_envelope(path, payload or {}, credential=self._credential)

    @classmethod
    def discover(
        cls,
        preferred_port: int,
        token: str,
        *,
        attempts: int = 101,
        client_factory: Callable[[int], httpx.Client | None] | None = None,
        timeout: float = 0.35,
        is_listening: Callable[[int], bool] = _loopback_port_is_open,
    ) -> "NapCatWebUIClient":
        """Find NapCat only in its documented bounded loopback fallback range."""
        preferred_port = _validate_port(preferred_port)
        _validate_token(token)
        if not 1 <= attempts <= 101:
            raise ValueError("NapCat WebUI 探测次数无效")
        last_error: BaseException | None = None
        upper = min(65535, preferred_port + attempts - 1)
        for port in range(preferred_port, upper + 1):
            # An HTTP attempt against a silent port burns the whole timeout, and
            # the fallback range is 101 wide.  Without this cheap filter a single
            # sweep outlasts NapCat's own start-up, so the caller's retry budget
            # is spent before the WebUI ever binds.
            if not is_listening(port):
                continue
            raw_client = client_factory(port) if client_factory else None
            candidate = cls(port, token, client=raw_client, timeout=timeout)
            try:
                candidate.login()
                return candidate
            except (NapCatAPIError, httpx.HTTPError, OSError) as exc:
                last_error = exc
                candidate.close()
        raise NapCatAPIError("未找到可信的 NapCat WebUI") from last_error

    @staticmethod
    def _validate_api_path(path: str) -> None:
        if path not in _ALLOWED_API_PATHS:
            raise NapCatAPIError("NapCat API 路径不在允许列表")

    def _post_envelope(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        credential: str | None,
        authentication_request: bool = False,
    ) -> Any:
        self._validate_api_path(path)
        headers = {"Accept": "application/json"}
        if credential is not None:
            headers["Authorization"] = f"Bearer {credential}"
        try:
            response = self._client.post(
                f"{self.origin}{path}",
                json=payload,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise NapCatAPIError("NapCat WebUI 暂时不可用") from exc

        if response.url.scheme != "http" or response.url.host != "127.0.0.1" or response.url.port != self.port:
            raise NapCatAPIError("NapCat WebUI 响应来源无效")
        if len(response.content) > _WEBUI_MAX_RESPONSE:
            raise NapCatAPIError("NapCat WebUI 响应过大")
        if response.status_code in {401, 403} and not authentication_request:
            raise NapCatAuthenticationError("NapCat WebUI 鉴权已失效")
        if response.status_code != 200:
            raise NapCatAPIError("NapCat WebUI HTTP 响应无效")
        try:
            envelope = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise NapCatAPIError("NapCat WebUI 响应格式无效") from exc
        if not isinstance(envelope, dict):
            raise NapCatAPIError("NapCat WebUI 响应格式无效")
        code = envelope.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise NapCatAPIError("NapCat WebUI 响应格式无效")
        if code != 0:
            message = envelope.get("message")
            normalized = str(message).strip().lower() if isinstance(message, str) else ""
            if not authentication_request and normalized in {
                "unauthorized",
                "authorization failed",
                "token has been revoked",
            }:
                raise NapCatAuthenticationError("NapCat WebUI 鉴权已失效")
            raise NapCatAPIError(_safe_error_message(message))
        return envelope.get("data")


@dataclass(frozen=True, repr=False)
class NapCatLoginSnapshot:
    state: str
    online: bool = False
    offline: bool = False
    self_id: str | None = None
    nickname: str | None = None
    avatar_url: str | None = None
    qr_code: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "online": self.online,
            "offline": self.offline,
            "self_id": self.self_id,
            "nickname": self.nickname,
            "avatar_url": self.avatar_url,
            "qr_code": self.qr_code,
            "error": self.error,
        }

    def __repr__(self) -> str:
        return (
            "NapCatLoginSnapshot("
            f"state={self.state!r}, online={self.online}, offline={self.offline}, "
            f"self_id_present={self.self_id is not None}, "
            f"qr_present={self.qr_code is not None}, error_present={self.error is not None})"
        )


def _extract_quick_uins(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, list):
        for item in value:
            found.update(_extract_quick_uins(item))
    elif isinstance(value, dict):
        for key in ("uin", "qq", "account"):
            candidate = value.get(key)
            if isinstance(candidate, (str, int)):
                normalized = str(candidate)
                if _UIN_PATTERN.fullmatch(normalized):
                    found.add(normalized)
        for key in ("list", "accounts", "data"):
            if key in value:
                found.update(_extract_quick_uins(value[key]))
    elif isinstance(value, (str, int)):
        normalized = str(value)
        if _UIN_PATTERN.fullmatch(normalized):
            found.add(normalized)
    return found


def _is_trusted_qr_host(hostname: str, domain: str) -> bool:
    return hostname == domain or hostname.endswith(f".{domain}")


def _render_qr_payload(payload: str) -> str:
    """Rasterise a login deep link, which is all the desktop shell can display."""
    buffer = io.BytesIO()
    try:
        segno.make(payload, error="m").save(buffer, kind="png", scale=6, border=2)
    except Exception as exc:  # noqa: BLE001 - encoder boundary
        raise NapCatAPIError("NapCat 二维码渲染失败") from exc
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    rendered = f"data:image/png;base64,{encoded}"
    if len(rendered) > _QR_MAX_ENCODED:
        raise NapCatAPIError("NapCat 二维码格式无效")
    return rendered


def _normalize_qr_code(value: Any) -> str:
    """Return an image the renderer can draw, whatever shape NapCat reported."""
    if not isinstance(value, str) or not value or len(value) > _QR_MAX_ENCODED:
        raise NapCatAPIError("NapCat 二维码格式无效")
    if value.startswith("data:image/"):
        match = re.fullmatch(
            r"data:image/(png|jpeg|gif);base64,([A-Za-z0-9+/=\r\n]+)", value
        )
        if match is None:
            raise NapCatAPIError("NapCat 二维码格式无效")
        try:
            decoded = base64.b64decode(match.group(2), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise NapCatAPIError("NapCat 二维码格式无效") from exc
        if not decoded or len(decoded) > 512 * 1024:
            raise NapCatAPIError("NapCat 二维码格式无效")
        return value

    parsed = urlsplit(value)
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in {None, 443}
        or parsed.fragment
    ):
        raise NapCatAPIError("NapCat 二维码来源无效")
    if _is_trusted_qr_host(hostname, _QR_IMAGE_DOMAIN):
        return value
    if _is_trusted_qr_host(hostname, _QR_PAYLOAD_DOMAIN):
        return _render_qr_payload(value)
    raise NapCatAPIError("NapCat 二维码来源无效")


def _normalize_avatar_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 4096:
        return None
    parsed = urlsplit(value)
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme == "https"
        and (hostname == "qlogo.cn" or hostname.endswith(".qlogo.cn"))
        and not parsed.username
        and not parsed.password
        and parsed.port in {None, 443}
        and not parsed.fragment
    ):
        return value
    return None


class NapCatLoginAdapter:
    """Convert NapCat's login endpoints into a minimal secret-free state machine."""

    def __init__(self, client: _WebUIRequester, *, target_uin: str | None) -> None:
        self._client = client
        self._target_uin = _validate_uin(target_uin)
        self._quick_issued = False
        self._quick_probes = 0
        self._qr_requested = False
        self._qr_source: str | None = None
        self._qr_code: str | None = None

    def __repr__(self) -> str:
        return (
            "NapCatLoginAdapter("
            f"target_set={self._target_uin is not None}, "
            f"quick_issued={self._quick_issued}, qr_present={self._qr_code is not None})"
        )

    def poll(self) -> NapCatLoginSnapshot:
        try:
            status = self._client.request("/api/QQLogin/CheckLoginStatus")
            if not isinstance(status, dict):
                raise NapCatAPIError("NapCat 登录状态格式无效")
            if status.get("isOffline") is True:
                return NapCatLoginSnapshot(
                    state="offline",
                    offline=True,
                    error=_safe_error_message(
                        status.get("loginError"), "QQ 当前离线"
                    ),
                )
            if status.get("isLogin") is True:
                return self._online_snapshot()

            quick_result = self._try_quick_login()
            if quick_result is not None:
                return quick_result
            return self._load_qr_code(status.get("qrcodeurl"))
        except NapCatError as exc:
            return NapCatLoginSnapshot(
                state="error", error=_safe_error_message(str(exc))
            )
        except (OSError, ValueError, TypeError) as exc:
            return NapCatLoginSnapshot(
                state="error", error=_safe_error_message(str(exc))
            )

    def refresh_qr(self) -> NapCatLoginSnapshot:
        self._qr_code = None
        self._qr_source = None
        self._qr_requested = False
        try:
            return self._load_qr_code()
        except NapCatError as exc:
            return NapCatLoginSnapshot(
                state="error", error=_safe_error_message(str(exc))
            )

    def _online_snapshot(self) -> NapCatLoginSnapshot:
        info = self._client.request("/api/QQLogin/GetQQLoginInfo")
        if not isinstance(info, dict):
            raise NapCatAPIError("NapCat 登录信息格式无效")
        raw_uin = info.get("uin")
        self_id = str(raw_uin) if isinstance(raw_uin, (str, int)) else None
        if self_id is not None and not _UIN_PATTERN.fullmatch(self_id):
            self_id = None
        if self._target_uin and self_id != self._target_uin:
            raise NapCatAPIError("登录账号与配置不匹配")
        nickname = info.get("nick")
        if not isinstance(nickname, str):
            nickname = None
        elif len(nickname) > 100:
            nickname = nickname[:100]
        return NapCatLoginSnapshot(
            state="online",
            online=True,
            self_id=self_id,
            nickname=nickname,
            avatar_url=_normalize_avatar_url(info.get("avatarUrl")),
        )

    def _try_quick_login(self) -> NapCatLoginSnapshot | None:
        """Keep looking for the account until the list settles or the budget ends.

        A single sample is taken at the worst possible moment — the first poll
        arrives while NapCat is still populating the list — so one empty answer
        must not condemn the session to a QR it does not need. ``SetQuickLogin``
        is still issued at most once: a second one would restart a login already
        under way.
        """
        if (
            self._quick_issued
            or self._target_uin is None
            or self._quick_probes >= QUICK_LOGIN_PROBE_BUDGET
        ):
            return None
        self._quick_probes += 1
        try:
            quick_list = self._client.request(
                "/api/QQLogin/GetQuickLoginListNew"
            )
        except NapCatError:
            quick_list = self._client.request("/api/QQLogin/GetQuickLoginList")
        if self._target_uin not in _extract_quick_uins(quick_list):
            return None
        self._quick_issued = True
        try:
            self._client.request(
                "/api/QQLogin/SetQuickLogin", {"uin": self._target_uin}
            )
        except NapCatError:
            return None
        return NapCatLoginSnapshot(state="quick_login")

    def _load_qr_code(self, reported: Any = None) -> NapCatLoginSnapshot:
        """Publish the code NapCat is currently honouring, not the first one seen.

        NapCat rotates the login code every couple of minutes and reports the
        live one on every ``CheckLoginStatus``, so following that field keeps the
        image scannable for free. Pinning the first code instead leaves an
        expired image on screen: the phone still shows an authorisation prompt,
        it just lands on a session NapCat already discarded.
        """
        if isinstance(reported, str) and reported:
            if reported != self._qr_source:
                self._qr_code = _normalize_qr_code(reported)
                self._qr_source = reported
            return NapCatLoginSnapshot(state="qr_required", qr_code=self._qr_code)
        if self._qr_code is not None:
            return NapCatLoginSnapshot(state="qr_required", qr_code=self._qr_code)
        if not self._qr_requested:
            self._client.request("/api/QQLogin/RefreshQRcode")
            self._qr_requested = True
        response = self._client.request("/api/QQLogin/GetQQLoginQrcode")
        if not isinstance(response, dict):
            raise NapCatAPIError("NapCat 二维码格式无效")
        raw = response.get("qrcode")
        self._qr_code = _normalize_qr_code(raw)
        self._qr_source = raw if isinstance(raw, str) else None
        return NapCatLoginSnapshot(
            state="qr_required", qr_code=self._qr_code
        )


__all__ = [
    "QUICK_LOGIN_PROBE_BUDGET",
    "NapCatAPIError",
    "NapCatAuthenticationError",
    "NapCatConfigFiles",
    "NapCatConfigWriter",
    "NapCatError",
    "NapCatLaunchPlan",
    "NapCatLoginAdapter",
    "NapCatLoginSnapshot",
    "NapCatWebUIClient",
    "generate_napcat_secret",
]
