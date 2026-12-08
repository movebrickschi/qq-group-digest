"""Run truthful Windows 11 threat and installed-release validation.

The harness installs only into a unique directory below ``build/windows-validation``.
It never kills processes by image name, never touches an existing QQ process, and
records unavailable interactive dependencies as not-run rather than inferring success.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_release import _verify_unsigned_authenticode  # noqa: E402
from scripts.release_metadata import (  # noqa: E402
    sha256_file,
    verify_release_manifest,
    write_release_manifest,
)

BUILD = ROOT / "build"
DESKTOP = ROOT / "desktop"
RELEASE = DESKTOP / "release"
VALIDATION_ROOT = BUILD / "windows-validation"
DEFAULT_INSTALLER = RELEASE / "QQ-Group-Digest-Setup-0.1.0-x64.exe"
REPORT_NAME = "windows-validation-report.json"
WM_CLOSE = 0x0010


class ValidationError(RuntimeError):
    """A measured Windows validation scenario failed."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _atomic_json(path: Path, value: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}-{secrets.token_hex(8)}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(temporary, path)
    return path


def _safe_validation_root(path: Path) -> Path:
    candidate = Path(path).resolve()
    root = VALIDATION_ROOT.resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ValidationError(f"验收目录必须是 {root} 的唯一子目录")
    return candidate


def _command_path(name: str) -> str:
    if os.name == "nt" and not Path(name).suffix:
        shim = shutil.which(f"{name}.cmd")
        if shim:
            return shim
    return name


def _run(
    argv: Sequence[str],
    *,
    cwd: Path = ROOT,
    env: Mapping[str, str] | None = None,
    timeout: float = 300,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    command = list(argv)
    command[0] = _command_path(command[0])
    started = time.monotonic()
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=timeout,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    evidence = {
        "exit_code": completed.returncode,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
        "summary": (lines[-1][:300] if lines else "no-output"),
    }
    if completed.returncode != 0:
        raise ValidationError(
            f"命令失败（{completed.returncode}）：{' '.join(str(item) for item in argv)}"
        )
    return completed, evidence


def _is_administrator() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _windows_build() -> int:
    return int(sys.getwindowsversion().build)  # type: ignore[attr-defined]


def _window_handles_for_pid(pid: int) -> list[int]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handles: list[int] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    @callback_type
    def callback(hwnd: int, _parameter: int) -> bool:
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if int(owner.value) == pid and user32.IsWindowVisible(hwnd):
            handles.append(int(hwnd))
        return True

    if not user32.EnumWindows(callback, 0):
        raise OSError(ctypes.get_last_error(), "EnumWindows failed")
    return handles


def _close_window(hwnd: int) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL
    if not user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
        raise OSError(ctypes.get_last_error(), "PostMessageW(WM_CLOSE) failed")


def _terminate_owned_pid(pid: int) -> None:
    subprocess.run(
        ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=30,
    )


def _wait_for_window(process: subprocess.Popen[str], timeout: float = 30) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        return_code = process.poll()
        if return_code is not None:
            raise ValidationError(f"已安装应用在显示窗口前退出：{return_code}")
        handles = _window_handles_for_pid(process.pid)
        if handles:
            return handles[0]
        time.sleep(0.2)
    raise ValidationError("已安装应用未在期限内显示首次启动窗口")


def _scan_canaries(root: Path, canaries: Sequence[str]) -> dict[str, Any]:
    encoded = {value: value.encode("utf-8") for value in canaries}
    scanned = 0
    matches: list[str] = []
    if root.exists():
        for path in root.rglob("*"):
            if path.is_symlink() or path.is_junction() or not path.is_file():
                continue
            try:
                if path.stat().st_size > 5 * 1024 * 1024:
                    continue
                payload = path.read_bytes()
            except OSError:
                continue
            scanned += 1
            if any(value in payload for value in encoded.values()):
                matches.append(path.relative_to(root).as_posix())
    if matches:
        raise ValidationError("秘密 canary 被持久化：" + ", ".join(sorted(matches)))
    return {"files_scanned": scanned, "matches": []}


def _installed_layout(install_root: Path) -> tuple[Path, Path, Path]:
    executable = install_root / "QQ Group Digest.exe"
    resources = install_root / "resources"
    sidecar = resources / "sidecar" / "qq-digest.exe"
    required = (
        executable,
        resources / "app.asar",
        sidecar,
        resources / "napcat" / "NapCatWinBootMain.exe",
        resources / "napcat" / "NapCatWinBootHook.dll",
        resources / "napcat" / "napcat.mjs",
        resources / "napcat" / "node_modules" / "express" / "package.json",
        resources / "release-metadata" / "python-runtime.cdx.json",
        resources / "THIRD_PARTY_NOTICES.md",
        resources / "licenses" / "QQ-Group-Digest-LICENSE.txt",
    )
    missing = [str(path.relative_to(install_root)) for path in required if not path.is_file()]
    linked = [
        str(path.relative_to(install_root))
        for path in required
        if path.exists() and (path.is_symlink() or path.is_junction())
    ]
    if missing or linked:
        raise ValidationError(
            f"已安装布局不完整：missing={missing!r}, linked={linked!r}"
        )
    return executable, resources, sidecar


def _validate_sidecar_help(sidecar: Path) -> dict[str, Any]:
    completed, evidence = _run(
        [str(sidecar), "--help"], cwd=sidecar.parent, timeout=30
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    required = ("desktop-runtime", "desktop-setup")
    if any(name not in output for name in required):
        raise ValidationError("已安装 sidecar --help 缺少桌面命令")
    return {**evidence, "required_commands": list(required)}


def _find_uninstaller(install_root: Path) -> Path:
    candidates = sorted(
        {
            path.resolve()
            for pattern in ("Uninstall*.exe", "unins*.exe")
            for path in install_root.glob(pattern)
            if path.is_file() and not path.is_symlink() and not path.is_junction()
        }
    )
    if len(candidates) != 1:
        raise ValidationError(f"未找到唯一卸载器：{[path.name for path in candidates]}")
    return candidates[0]


def _wait_removed(path: Path, timeout: float = 30) -> bool:
    deadline = time.monotonic() + timeout
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    return not path.exists()


def _install_leftovers(path: Path) -> list[str]:
    """List everything still inside an install root, empty when fully cleaned."""
    if not path.exists():
        return []
    try:
        return sorted(item.relative_to(path).as_posix() for item in path.rglob("*"))
    except OSError:
        return ["<unreadable>"]


def _wait_emptied(path: Path, timeout: float = 30) -> bool:
    """Wait until an install root holds no entries; the NSIS uninstaller may
    leave the now-empty directory itself in place, which is not a leftover."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _install_leftovers(path):
            return True
        time.sleep(0.2)
    return not _install_leftovers(path)


def _probe_ollama() -> tuple[str, dict[str, Any]]:
    request = urllib.request.Request(
        "http://127.0.0.1:11434/api/tags",
        method="GET",
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:  # noqa: S310 - fixed loopback URL
            payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
        models = payload.get("models") if isinstance(payload, dict) else None
        return "passed-loopback-service-reachable", {
            "http_status": int(response.status),
            "model_count": len(models) if isinstance(models, list) else 0,
        }
    except (OSError, UnicodeDecodeError, ValueError, urllib.error.URLError) as exc:
        return "not-run-local-service-unavailable", {"reason": type(exc).__name__}


def _qq_process_count() -> int:
    script = (
        "$items=@(Get-Process -Name QQ -ErrorAction SilentlyContinue);"
        "[ordered]@{count=$items.Count}|ConvertTo-Json -Compress"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise ValidationError("无法读取外部 QQ 进程状态")
    try:
        value = json.loads(completed.stdout)
        count = value["count"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValidationError("外部 QQ 进程状态格式无效") from exc
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ValidationError("外部 QQ 进程计数无效")
    return count


class ScenarioRecorder:
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report

    def run(self, scenario_id: str, operation: Callable[[], Mapping[str, Any]]) -> Mapping[str, Any]:
        started_at = _utc_now()
        started = time.monotonic()
        try:
            evidence = dict(operation())
        except Exception as exc:
            self.report["scenarios"].append(
                {
                    "id": scenario_id,
                    "status": "failed",
                    "started_at": started_at,
                    "completed_at": _utc_now(),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                    "error_type": type(exc).__name__,
                }
            )
            raise
        self.report["scenarios"].append(
            {
                "id": scenario_id,
                "status": "passed",
                "started_at": started_at,
                "completed_at": _utc_now(),
                "duration_ms": round((time.monotonic() - started) * 1000),
                "evidence": evidence,
            }
        )
        return evidence

    def not_run(self, scenario_id: str, reason: str, evidence: Mapping[str, Any] | None = None) -> None:
        self.report["scenarios"].append(
            {
                "id": scenario_id,
                "status": "not-run",
                "reason": reason,
                "evidence": dict(evidence or {}),
            }
        )


def _update_release_manifest(
    manifest: Mapping[str, Any],
    report_path: Path,
    validation: Mapping[str, str],
) -> Path:
    artifacts: dict[str, Path] = {}
    for label, entry in manifest["artifacts"].items():
        if label == "windows_validation_report":
            continue
        artifacts[str(label)] = RELEASE / str(entry["filename"])
    artifacts["windows_validation_report"] = report_path
    path = write_release_manifest(
        output_dir=RELEASE,
        artifacts=artifacts,
        toolchain={str(key): str(value) for key, value in manifest["toolchain"].items()},
        napcat={str(key): str(value) for key, value in manifest["napcat"].items()},
        validation={str(key): str(value) for key, value in validation.items()},
        signed=bool(manifest["signed"]),
        signature_status=str(manifest["signature_status"]),
    )
    verify_release_manifest(path)
    return path


def run_validation(installer: Path = DEFAULT_INSTALLER) -> Path:
    if os.name != "nt" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise ValidationError("Windows installed E2E 仅支持 Windows x64")
    if not _is_administrator():
        raise ValidationError("per-machine NSIS 验收需要管理员权限")
    build_number = _windows_build()
    if build_number < 22000:
        raise ValidationError("当前机器不是 Windows 11；不得将其记录为 Windows 11 验收")

    installer = Path(installer).resolve()
    if not installer.is_file() or installer.is_symlink() or installer.is_junction():
        raise ValidationError(f"安装器无效：{installer}")
    manifest_path = RELEASE / "release-manifest.json"
    manifest = verify_release_manifest(manifest_path)
    manifest_input_hash = sha256_file(manifest_path)
    signature_status = _verify_unsigned_authenticode(
        {
            "application": RELEASE / "win-unpacked" / "QQ Group Digest.exe",
            "installer": installer,
        }
    )
    if signature_status != manifest["signature_status"]:
        raise ValidationError("真实 Authenticode 与发布清单不一致")

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
    run_root = _safe_validation_root(VALIDATION_ROOT / run_id)
    install_root = run_root / "install"
    profile_root = run_root / "profile"
    roaming = profile_root / "Roaming"
    local = profile_root / "Local"
    run_root.mkdir(parents=True)

    report: dict[str, Any] = {
        "schema_version": 1,
        "product": "QQ Group Digest",
        "started_at": _utc_now(),
        "completed_at": None,
        "run_id": run_id,
        "release": {
            "installer": installer.name,
            "installer_sha256": sha256_file(installer),
            "manifest_input_sha256": manifest_input_hash,
            "signature_status": signature_status,
        },
        "environment": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "build": build_number,
            "machine": platform.machine(),
            "python": platform.python_version(),
            "node": None,
            "pnpm": None,
            "administrator": True,
        },
        "scenarios": [],
        "validation": {},
    }
    recorder = ScenarioRecorder(report)
    application_process: subprocess.Popen[str] | None = None
    uninstall_completed = False
    report_path = RELEASE / REPORT_NAME
    failure_report_path = run_root / REPORT_NAME

    try:
        node, node_evidence = _run(["node", "--version"], timeout=30)
        pnpm, pnpm_evidence = _run(["pnpm", "--version"], timeout=30)
        report["environment"]["node"] = (node.stdout or "").strip().removeprefix("v")
        report["environment"]["pnpm"] = (pnpm.stdout or "").strip()
        report["environment"]["tool_probe"] = {
            "node": node_evidence,
            "pnpm": pnpm_evidence,
        }

        recorder.run(
            "python-threat-suite",
            lambda: _run([sys.executable, "-m", "pytest", "-q"], timeout=900)[1],
        )
        recorder.run(
            "electron-threat-suite",
            lambda: _run(["pnpm", "test"], cwd=DESKTOP, timeout=300)[1],
        )
        recorder.run(
            "electron-syntax-check",
            lambda: _run(["pnpm", "run", "check"], cwd=DESKTOP, timeout=300)[1],
        )
        recorder.run(
            "vendored-napcat-integrity",
            lambda: _run([sys.executable, "scripts/verify_napcat_source.py"], timeout=300)[1],
        )
        recorder.run(
            "real-windows-job-ownership",
            lambda: _run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "tests/test_napcat_supervisor.py",
                    "-k",
                    "real_windows_job_kills_only_owned_parent_and_descendant",
                ],
                timeout=180,
            )[1],
        )

        install_arguments = [str(installer), "/S", f"/D={install_root}"]
        recorder.run(
            "nsis-silent-install",
            lambda: _run(install_arguments, timeout=600)[1],
        )
        executable, resources, sidecar = _installed_layout(install_root)
        first_executable_hash = sha256_file(executable)
        recorder.run(
            "installed-layout-and-sidecar",
            lambda: {
                "application_sha256": first_executable_hash,
                "resource_file_count": sum(1 for path in resources.rglob("*") if path.is_file()),
                "sidecar_help": _validate_sidecar_help(sidecar),
            },
        )

        recorder.run(
            "nsis-repeat-install-upgrade",
            lambda: _run(install_arguments, timeout=600)[1],
        )
        executable, resources, sidecar = _installed_layout(install_root)
        second_executable_hash = sha256_file(executable)
        if second_executable_hash != first_executable_hash:
            raise ValidationError("重复安装后主 EXE 哈希发生变化")

        qq_count = _qq_process_count()
        report["environment"]["external_qq_process_count"] = qq_count
        canaries = [
            "validation-token-" + secrets.token_hex(16),
            "validation-password-" + secrets.token_hex(16),
            "validation-cookie-" + secrets.token_hex(16),
        ]
        launch_env = dict(os.environ)
        launch_env.update(
            {
                "APPDATA": str(roaming),
                "LOCALAPPDATA": str(local),
                "QQDIGEST_VALIDATION_TOKEN": canaries[0],
                "NAPCAT_WEBUI_SECRET_KEY": canaries[1],
                "QQDIGEST_ONEBOT_COOKIE": canaries[2],
            }
        )
        roaming.mkdir(parents=True)
        local.mkdir(parents=True)
        launch_started = time.monotonic()
        application_process = subprocess.Popen(
            [str(executable)],
            cwd=install_root,
            env=launch_env,
            text=True,
            shell=False,
        )
        hwnd = _wait_for_window(application_process)
        recorder.run(
            "installed-first-launch",
            lambda: {
                "pid": application_process.pid,
                "window_detected": True,
                "startup_ms": round((time.monotonic() - launch_started) * 1000),
                "isolated_profile": True,
            },
        )
        _close_window(hwnd)
        try:
            exit_code = application_process.wait(timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise ValidationError("WM_CLOSE 后应用未在期限内退出") from exc
        if exit_code != 0:
            raise ValidationError(f"WM_CLOSE 后应用退出码异常：{exit_code}")
        recorder.run(
            "installed-graceful-exit",
            lambda: {"exit_code": exit_code, "method": "WM_CLOSE", "owned_pid": application_process.pid},
        )
        application_process = None
        recorder.run(
            "secret-canary-persistence-scan",
            lambda: _scan_canaries(profile_root, canaries),
        )

        uninstaller = _find_uninstaller(install_root)
        recorder.run(
            "nsis-silent-uninstall",
            lambda: _run([str(uninstaller), "/S"], cwd=run_root, timeout=600)[1],
        )
        if not _wait_emptied(install_root, timeout=60):
            raise ValidationError(
                f"卸载后安装目录仍有残留：{_install_leftovers(install_root)}"
            )
        install_root_removed = _wait_removed(install_root, timeout=5)
        recorder.run(
            "nsis-uninstall-cleanup",
            lambda: {
                "install_root_leftovers": [],
                "install_root_directory_removed": install_root_removed,
            },
        )
        uninstall_completed = True
        if not profile_root.is_dir():
            raise ValidationError("卸载不应删除隔离用户数据（deleteAppDataOnUninstall=false）")

        ollama_status, ollama_evidence = _probe_ollama()
        if ollama_status.startswith("passed-"):
            recorder.run("ollama-loopback-live", lambda: ollama_evidence)
        else:
            recorder.not_run("ollama-loopback-live", ollama_status, ollama_evidence)

        recorder.not_run(
            "windows-10-x64",
            "not-run-no-machine",
            {"available_windows_build": build_number},
        )
        recorder.not_run(
            "qq-qr-and-quick-login-live",
            "not-run-requires-interactive-account",
            {"external_qq_process_count": qq_count},
        )
        recorder.not_run(
            "onebot-and-disconnect-live",
            "not-run-requires-interactive-account",
        )
        recorder.not_run(
            "authenticode-signature",
            "unsigned-no-certificate",
        )

        validation = dict(manifest["validation"])
        validation.update(
            {
                "threat_tests": "passed-windows-11-x64",
                "windows_11_x64": "passed-installed-e2e",
                "windows_10_x64": "not-run-no-machine",
                "installer_silent_install": "passed-windows-11-x64",
                "installer_upgrade": "passed-repeat-install-windows-11-x64",
                "installer_uninstall_cleanup": (
                    "passed-install-root-removed"
                    if install_root_removed
                    else "passed-install-root-emptied-directory-remains"
                ),
                "installer_interactive": "not-run-automated-silent-only",
                "installed_first_launch": "passed-isolated-profile-windows-11-x64",
                "application_exit": "passed-wm-close-windows-11-x64",
                "installer_uninstall": "passed-windows-11-x64",
                "job_object_ownership": "passed-real-windows-job-e2e",
                "secret_canary": "passed-no-persistence",
                "qr_login": "not-run-requires-interactive-account",
                "quick_login": "not-run-requires-interactive-account",
                "onebot_live": "not-run-requires-interactive-account",
                "disconnect_live": "not-run-requires-interactive-account",
                "ollama_live": ollama_status,
                "code_signature": signature_status,
            }
        )
        report["validation"] = validation
        report["completed_at"] = _utc_now()
        _atomic_json(report_path, report)
        _update_release_manifest(manifest, report_path, validation)
        return report_path
    except Exception:
        report["completed_at"] = _utc_now()
        report["validation"] = {"windows_11_x64": "failed-installed-e2e"}
        _atomic_json(failure_report_path, report)
        raise
    finally:
        if application_process is not None and application_process.poll() is None:
            _terminate_owned_pid(application_process.pid)
            try:
                application_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if install_root.exists() and not uninstall_completed:
            try:
                uninstaller = _find_uninstaller(install_root)
                _run([str(uninstaller), "/S"], cwd=run_root, timeout=600)
                _wait_emptied(install_root, timeout=60)
            except Exception:
                pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行 Windows 11 安装与威胁验收")
    parser.add_argument("--installer", type=Path, default=DEFAULT_INSTALLER)
    args = parser.parse_args(argv)
    try:
        report = run_validation(args.installer)
    except (OSError, ValidationError, subprocess.SubprocessError) as exc:
        print(f"Windows 验收失败：{exc}", file=sys.stderr)
        return 1
    print(f"Windows 验收完成：{report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
