"""First-run desktop setup: local dependency probes and atomic configuration."""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml

from ..config import DEFAULT_OPENAI_BASE_URL, DEFAULT_OPENAI_MODEL
from ..llm_health import find_ollama_executable
from .paths import DesktopPaths, migrate_legacy_layout

SETUP_MESSAGE_PREFIX = "QQDIGEST_SETUP "
_ACCOUNT_RE = re.compile(r"^[1-9][0-9]{4,19}$")
_MODEL_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")
#: 云端 API Key 允许的形态：可见 ASCII、长度有上限。可空（运行时再报），非空时挡住
#: 换行与控制字符，避免被塞进 Authorization 请求头。
_API_KEY_RE = re.compile(r"^[\x21-\x7e]{1,512}$")
_ALLOWED_CONFIG_KEYS = {
    "qq_uin",
    "tencent_files_dir",
    "ollama_base_url",
    "ollama_model",
    "data_source",
    "llm_provider",
    "openai_base_url",
    "openai_api_key",
    "openai_model",
}
#: 数据源：``local`` 解密本机 QQ 库（免第二个号、免扫码）；``onebot`` 走 NapCat 实时接入。
_DATA_SOURCES = {"local", "onebot"}
#: 摘要后端：``ollama`` 本机推理；``openai`` OpenAI 兼容云端。
_LLM_PROVIDERS = {"ollama", "openai"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_QQ_UNINSTALL_SUBKEYS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\QQ",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\QQ",
)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MAX_IMAGE_PATH_CHARS = 32768


class DesktopSetupError(RuntimeError):
    """An untrusted setup request or local setup operation is invalid."""


@dataclass(frozen=True)
class QQAccountCandidate:
    uin: str
    tencent_files_root: Path
    has_database: bool


@dataclass(frozen=True)
class OllamaProbe:
    """首启向导对本机 Ollama 的一次探测。

    ``installed`` 与 ``reachable`` 是两件事，向导必须分开说：都为假是「没装」，装了
    没起则要引导用户去启动它。只说一句「未连接」，用户根本不知道该去装还是去点开。
    """

    reachable: bool
    base_url: str
    models: tuple[str, ...]
    error: str | None
    installed: bool = False


def _unique_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    unique: list[Path] = []
    for value in paths:
        path = Path(value)
        key = os.path.normcase(str(path.resolve(strict=False)))
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def discover_tencent_roots(
    environment: Mapping[str, str] | None = None,
) -> list[Path]:
    """Discover existing Tencent Files roots without traversing arbitrary drives."""
    env = os.environ if environment is None else environment
    candidates: list[Path] = []
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                personal, _ = winreg.QueryValueEx(key, "Personal")
                candidates.append(Path(os.path.expandvars(str(personal))) / "Tencent Files")
        except OSError:
            pass
    user_profile = env.get("USERPROFILE")
    if user_profile:
        candidates.append(Path(user_profile) / "Documents" / "Tencent Files")
    candidates.append(Path.home() / "Documents" / "Tencent Files")
    return [
        path
        for path in _unique_paths(candidates)
        if path.is_dir() and not path.is_symlink()
    ]


def discover_qq_accounts(roots: Iterable[Path]) -> list[QQAccountCandidate]:
    """Enumerate numeric account directories directly below known Tencent roots."""
    accounts: dict[str, QQAccountCandidate] = {}
    for root in _unique_paths(Path(item) for item in roots):
        if root.is_symlink() or not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if (
                not _ACCOUNT_RE.fullmatch(child.name)
                or child.is_symlink()
                or not child.is_dir()
            ):
                continue
            candidate = QQAccountCandidate(
                uin=child.name,
                tencent_files_root=root,
                has_database=(child / "nt_qq" / "nt_db").is_dir(),
            )
            previous = accounts.get(candidate.uin)
            if previous is None or (candidate.has_database and not previous.has_database):
                accounts[candidate.uin] = candidate
    return sorted(accounts.values(), key=lambda item: item.uin)


def _executable_from_registry_value(value: object) -> str:
    """Strip the quoting and icon index Windows uninstall entries may carry."""
    raw = str(value or "").strip()
    if raw.startswith('"'):
        closing = raw.find('"', 1)
        return (raw[1:closing] if closing > 0 else raw[1:]).strip()
    head, comma, tail = raw.rpartition(",")
    if comma and tail.strip().lstrip("-").isdigit():
        return head.strip()
    return raw


def registry_qq_candidates() -> list[Path]:
    """Read QQNT's own uninstall entry, which records non-default install drives."""
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []
    candidates: list[Path] = []
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for subkey in _QQ_UNINSTALL_SUBKEYS:
            try:
                with winreg.OpenKey(root, subkey) as key:
                    for name in ("DisplayIcon", "InstallLocation", "UninstallString"):
                        try:
                            value, _ = winreg.QueryValueEx(key, name)
                        except OSError:
                            continue
                        cleaned = _executable_from_registry_value(value)
                        if not cleaned:
                            continue
                        path = Path(os.path.expandvars(cleaned))
                        if not path.is_absolute():
                            continue
                        candidates.append(
                            path.with_name("QQ.exe")
                            if path.suffix.lower() == ".exe"
                            else path / "QQ.exe"
                        )
            except OSError:
                continue
    return candidates


def running_qq_executables() -> list[Path]:
    """Resolve full image paths of running QQ.exe processes; failures are non-fatal."""
    if os.name != "nt":
        return []
    pids = running_qq_pids()
    if not pids:
        return []
    paths: list[Path] = []
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        )
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        for pid in pids:
            handle = kernel32.OpenProcess(
                _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                continue
            try:
                size = wintypes.DWORD(_MAX_IMAGE_PATH_CHARS)
                buffer = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(size)
                ):
                    paths.append(Path(buffer.value))
            finally:
                kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - a discovery fallback must stay non-fatal
        return paths
    return paths


def discover_qq_installations(
    environment: Mapping[str, str] | None = None,
    *,
    registry_probe: Callable[[], list[Path]] = registry_qq_candidates,
    process_probe: Callable[[], list[Path]] = running_qq_executables,
) -> list[Path]:
    """Find QQ.exe in default locations, then via the registry and running QQ."""
    env = os.environ if environment is None else environment
    candidates: list[Path] = []
    for name in ("ProgramFiles", "ProgramFiles(x86)"):
        if env.get(name):
            candidates.append(Path(env[name]) / "Tencent" / "QQNT" / "QQ.exe")
    if env.get("LOCALAPPDATA"):
        local = Path(env["LOCALAPPDATA"])
        candidates.extend(
            [
                local / "Programs" / "Tencent" / "QQNT" / "QQ.exe",
                local / "Tencent" / "QQ" / "QQ.exe",
            ]
        )
    # QQNT installs anywhere the user points it, so the fixed list above misses
    # common setups; the registry entry and the running client know the truth.
    for probe in (registry_probe, process_probe):
        try:
            candidates.extend(Path(item) for item in probe())
        except Exception:  # noqa: BLE001 - discovery must never break setup
            continue
    return [
        path
        for path in _unique_paths(candidates)
        if path.name.lower() == "qq.exe" and path.is_file() and not path.is_symlink()
    ]


def running_qq_pids() -> list[int]:
    """Return QQ.exe process IDs on Windows; probe failures are non-fatal."""
    if os.name != "nt":
        return []
    try:
        from ..decrypt import find_qq_pids

        return [int(pid) for pid in find_qq_pids() if int(pid) > 0]
    except Exception:
        return []


def normalize_ollama_base_url(value: Any) -> str:
    raw = str(value or "http://127.0.0.1:11434").strip()
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise DesktopSetupError(f"Ollama 地址无效：{exc}") from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise DesktopSetupError("Ollama 地址必须是无凭据的本机回环 HTTP 地址")
    netloc = parsed.hostname or "127.0.0.1"
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit(("http", netloc, "", "", ""))


def normalize_cloud_base_url(value: Any) -> str:
    """校验并规整云端 API 根地址：带主机名的 http(s) URL，无凭据 / 查询 / 片段。

    与本机 Ollama 不同，云端地址是公网服务商域名，因此**不**做回环限制；但仍拒绝带
    用户名 / 密码、查询串、片段的畸形地址，避免把奇怪的东西塞进请求 URL。保留 ``path``
    （服务商可能要求 ``/v1`` 之类前缀），只去掉多余的结尾斜杠。
    """
    raw = str(value or "").strip()
    if not raw:
        raise DesktopSetupError("云端 API 地址不能为空")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise DesktopSetupError(f"云端 API 地址无效：{exc}") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise DesktopSetupError("云端 API 地址必须是无凭据的 http(s) URL")
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")
    )


def _bounded_probe_error(exc: Exception) -> str:
    # Setup probes are diagnostics, not logs. Avoid reflecting URLs, tokens, or
    # arbitrary exception detail back into the sandboxed renderer.
    name = type(exc).__name__
    return f"无法连接 Ollama（{name}）"[:300]


def probe_ollama(
    base_url: Any = "http://127.0.0.1:11434",
    *,
    request_get: Callable[..., Any] = httpx.get,
    timeout: float = 2.0,
) -> OllamaProbe:
    normalized = normalize_ollama_base_url(base_url)
    try:
        response = request_get(f"{normalized}/api/tags", timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ValueError("invalid tags response")
        names: set[str] = set()
        for item in payload["models"]:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and _MODEL_RE.fullmatch(name.strip()):
                names.add(name.strip())
        return OllamaProbe(True, normalized, tuple(sorted(names)), None, True)
    except Exception as exc:  # noqa: BLE001 - a probe must remain non-fatal
        # 连不上时才去翻可执行文件：连得上就说明装了，多一次磁盘遍历没有意义。
        installed = find_ollama_executable() is not None
        return OllamaProbe(
            False, normalized, (), _bounded_probe_error(exc), installed
        )


def _validate_config_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DesktopSetupError("首次配置必须是对象")
    unknown = set(payload) - _ALLOWED_CONFIG_KEYS
    if unknown:
        raise DesktopSetupError(f"首次配置包含未知字段：{sorted(unknown)[0]}")

    qq_uin = str(payload.get("qq_uin") or "").strip()
    if not _ACCOUNT_RE.fullmatch(qq_uin):
        raise DesktopSetupError("QQ 号必须是 5 到 20 位数字且不能以 0 开头")

    root_value = payload.get("tencent_files_dir")
    root: Path | None = None
    if root_value not in (None, ""):
        root = Path(str(root_value))
        if not root.is_absolute():
            raise DesktopSetupError("Tencent Files 必须是绝对路径")
        if root.is_symlink() or not root.is_dir():
            raise DesktopSetupError("Tencent Files 目录不存在或不安全")
        account_dir = root / qq_uin
        if account_dir.is_symlink() or not account_dir.is_dir():
            raise DesktopSetupError("Tencent Files 中不存在所选 QQ 账号")

    base_url = normalize_ollama_base_url(payload.get("ollama_base_url"))
    model = str(payload.get("ollama_model") or "qwen3:8b").strip()
    if not _MODEL_RE.fullmatch(model):
        raise DesktopSetupError("Ollama 模型名称无效")

    data_source = str(payload.get("data_source") or "local").strip().lower()
    if data_source not in _DATA_SOURCES:
        raise DesktopSetupError("数据源必须是 local 或 onebot")

    llm_provider = str(payload.get("llm_provider") or "ollama").strip().lower()
    if llm_provider not in _LLM_PROVIDERS:
        raise DesktopSetupError("模型后端必须是 ollama 或 openai")

    openai_base_url = normalize_cloud_base_url(
        payload.get("openai_base_url") or DEFAULT_OPENAI_BASE_URL
    )
    openai_model = str(payload.get("openai_model") or DEFAULT_OPENAI_MODEL).strip()
    if not _MODEL_RE.fullmatch(openai_model):
        raise DesktopSetupError("云端模型名称无效")
    openai_api_key = str(payload.get("openai_api_key") or "").strip()
    if openai_api_key and not _API_KEY_RE.fullmatch(openai_api_key):
        raise DesktopSetupError("云端 API Key 含非法字符")
    # 选了云端后端却没填 Key：现在拦下，别等到第一轮总结才 401。
    if llm_provider == "openai" and not openai_api_key:
        raise DesktopSetupError("选择云端后端时必须填写 API Key")

    return {
        "qq_uin": qq_uin,
        "tencent_files_dir": root,
        "ollama_base_url": base_url,
        "ollama_model": model,
        "data_source": data_source,
        "llm_provider": llm_provider,
        "openai_base_url": openai_base_url,
        "openai_api_key": openai_api_key,
        "openai_model": openai_model,
    }


def _publish_new_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.setup-{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as exc:
            raise DesktopSetupError(f"桌面配置已存在：{path}") from exc
        except OSError as exc:
            raise DesktopSetupError(f"无法创建桌面配置：{exc}") from exc
        try:
            path.chmod(0o600)
        except OSError:
            pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def create_desktop_config(
    paths: DesktopPaths,
    payload: Any,
) -> dict[str, Any]:
    """Create the initial config once; no API can overwrite an existing config."""
    config = _validate_config_payload(payload)
    paths.ensure_directories()
    if paths.config_file.exists() or paths.config_file.is_symlink():
        raise DesktopSetupError(f"桌面配置已存在：{paths.config_file}")
    data_source = config["data_source"]
    raw: dict[str, Any] = {
        "qq_uin": config["qq_uin"],
        "scan_interval_minutes": 1440,
        "lookback_hours": 24,
        "max_messages_per_group": 300,
        "group_whitelist": [],
        "min_messages_to_summarize": 5,
        "ollama": {
            "base_url": config["ollama_base_url"],
            "model": config["ollama_model"],
            "timeout_seconds": 180,
        },
        "llm": {
            "provider": config["llm_provider"],
            "openai": {
                "base_url": config["openai_base_url"],
                "api_key": config["openai_api_key"],
                "model": config["openai_model"],
                "timeout_seconds": 180,
            },
        },
        "paths": {
            "decrypted_dir": "data/decrypted",
            "reports_dir": "data/reports",
            "state_file": "data/state.json",
        },
        "onebot": {
            # 数据源为 local 时不拉起 NapCat：本地解密扫库读的是你日常登录的那个 QQ，
            # 不需要第二个号、不需要扫码。onebot 段落仍写全，方便日后切到实时接入。
            "enabled": data_source == "onebot",
            "mode": "reverse_ws",
            "host": "127.0.0.1",
            "port": 0,
            "path": "/",
            "access_token": secrets.token_urlsafe(32),
            "enable_http_webhook": False,
            "db_path": "data/onebot/messages.db",
            "digest_interval_minutes": 60,
        },
        "web": {
            "host": "127.0.0.1",
            "port": 0,
            "open_browser": False,
        },
        "schedule": {
            "enabled": False,
            "mode": "interval",
            "interval_minutes": 60,
            "times": ["09:00", "21:00"],
            "source": data_source,
            "misfire_grace_seconds": 300,
            "catch_up": False,
        },
    }
    if config["tencent_files_dir"] is not None:
        raw["tencent_files_dir"] = str(config["tencent_files_dir"])
    serialized = yaml.safe_dump(
        raw,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).encode("utf-8")
    _publish_new_file(paths.config_file, serialized)
    return {"created": True, "qq_uin": config["qq_uin"]}


def execute_setup_request(
    request: Any,
    *,
    paths: DesktopPaths,
    environment: Mapping[str, str] | None = None,
    tencent_roots: Iterable[Path] | None = None,
    qq_process_probe: Callable[[], list[int]] = running_qq_pids,
    qq_install_probe: Callable[[], list[Path]] | None = None,
    request_get: Callable[..., Any] = httpx.get,
) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise DesktopSetupError("setup 请求必须是对象")
    action = request.get("action")
    if action == "probe":
        allowed = {"action", "ollama_base_url"}
        if set(request) - allowed:
            raise DesktopSetupError("setup probe 包含未知字段")
        roots = (
            list(tencent_roots)
            if tencent_roots is not None
            else discover_tencent_roots(environment)
        )
        accounts = discover_qq_accounts(roots)
        pids = qq_process_probe()
        installs = (
            qq_install_probe()
            if qq_install_probe is not None
            else discover_qq_installations(environment)
        )
        ollama = probe_ollama(
            request.get("ollama_base_url"), request_get=request_get
        )
        return {
            "configured": paths.config_file.is_file(),
            "qq": {
                "installed": bool(installs),
                "running": bool(pids),
                "process_count": len(pids),
                "accounts": [
                    {
                        "uin": item.uin,
                        "tencent_files_root": str(item.tencent_files_root),
                        "has_database": item.has_database,
                    }
                    for item in accounts
                ],
            },
            "ollama": asdict(ollama),
        }
    if action == "commit":
        if set(request) != {"action", "config"}:
            raise DesktopSetupError("setup commit 字段无效")
        return create_desktop_config(paths, request["config"])
    if action == "migrate":
        if set(request) != {"action", "legacy_root"}:
            raise DesktopSetupError("setup migrate 字段无效")
        legacy_root = Path(str(request["legacy_root"]))
        if not legacy_root.is_absolute():
            raise DesktopSetupError("旧项目目录必须是绝对路径")
        result = migrate_legacy_layout(legacy_root, paths)
        return {"migration": asdict(result)}
    raise DesktopSetupError(f"未知 setup 操作：{action}")


def run_desktop_setup(
    *,
    environment: Mapping[str, str] | None = None,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> int:
    """Read one JSON setup request and emit one prefixed JSON response."""
    source = sys.stdin if input_stream is None else input_stream
    sink = sys.stdout if output_stream is None else output_stream
    try:
        raw = source.read(1024 * 1024 + 1)
        if len(raw.encode("utf-8")) > 1024 * 1024:
            raise DesktopSetupError("setup 请求过大")
        request = json.loads(raw)
        paths = DesktopPaths.from_environment(environment)
        result = execute_setup_request(
            request, paths=paths, environment=environment
        )
        response = {"ok": True, "result": result}
        code = 0
    except Exception as exc:  # noqa: BLE001 - one-shot protocol boundary
        response = {"ok": False, "error": str(exc)[:2000]}
        code = 1
    sink.write(
        SETUP_MESSAGE_PREFIX
        + json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    )
    sink.flush()
    return code
