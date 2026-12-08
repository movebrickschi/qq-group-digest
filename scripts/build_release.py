"""Build and verify the unsigned Windows x64 NSIS release end to end."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_napcat import build_napcat, validate_release_root  # noqa: E402
from scripts.build_sidecar import (  # noqa: E402
    build_sidecar,
    check_build_environment,
    load_release_lock,
    validate_sidecar_layout,
)
from scripts.release_metadata import (  # noqa: E402
    FIRST_PARTY_LICENSE,
    build_cyclonedx_sbom,
    collect_python_licenses,
    sha256_file,
    sha256_tree,
    verify_release_manifest,
    write_release_manifest,
)
from scripts.verify_napcat_source import load_manifest  # noqa: E402

PACKAGING = ROOT / "packaging" / "windows"
BUILD = ROOT / "build"
DESKTOP = ROOT / "desktop"
RELEASE_VENV = BUILD / "release-venv"
VENV_MARKER = RELEASE_VENV / ".qqdigest-requirements-sha256"
TOOLCHAIN_PATH = PACKAGING / "release-toolchain.json"
BUILD_REQUIREMENTS = PACKAGING / "requirements-build.lock"
RUNTIME_REQUIREMENTS = PACKAGING / "requirements-runtime.lock"
NAPCAT_MANIFEST_PATH = ROOT / "third_party" / "napcat.lock.json"
NAPCAT_SOURCE_PATH = ROOT / "third_party" / "napcat"


class ReleaseError(RuntimeError):
    """The release pipeline failed a reproducibility or integrity gate."""


def _run(
    argv: Sequence[str],
    *,
    cwd: Path = ROOT,
    capture: bool = False,
    timeout: int | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command = list(argv)
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=capture,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
            env=dict(env) if env is not None else None,
        )
    except FileNotFoundError:
        if os.name != "nt" or Path(command[0]).suffix:
            raise
        shim = shutil.which(f"{command[0]}.cmd")
        if shim is None:
            raise
        command[0] = shim
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=capture,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
            env=dict(env) if env is not None else None,
        )
    if completed.returncode != 0:
        detail = ((completed.stderr or completed.stdout) if capture else "") or ""
        detail = " ".join(detail.split())[-500:]
        raise ReleaseError(
            f"命令失败（{completed.returncode}）：{' '.join(argv)}"
            + (f"；{detail}" if detail else "")
        )
    return completed


_SIGNING_ENV_NAMES = (
    "CSC_LINK",
    "CSC_KEY_PASSWORD",
    "CSC_NAME",
    "WIN_CSC_LINK",
    "WIN_CSC_KEY_PASSWORD",
)


def _unsigned_build_environment(
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Refuse configured signing material and disable certificate autodiscovery."""
    env = dict(os.environ if base is None else base)
    configured = sorted(name for name in _SIGNING_ENV_NAMES if env.get(name, "").strip())
    autodiscovery = env.get("CSC_IDENTITY_AUTO_DISCOVERY", "").strip().lower()
    if autodiscovery and autodiscovery not in {"0", "false", "no"}:
        configured.append("CSC_IDENTITY_AUTO_DISCOVERY")
    if configured:
        raise ReleaseError(
            "unsigned 发布环境检测到签名配置：" + ", ".join(configured)
        )
    env["CSC_IDENTITY_AUTO_DISCOVERY"] = "false"
    return env


def _read_authenticode_status(
    path: Path,
    *,
    run: Any | None = None,
) -> dict[str, str | None]:
    """Read Authenticode from Windows instead of trusting builder log messages."""
    candidate = Path(path).resolve()
    if not candidate.is_file() or candidate.is_symlink() or candidate.is_junction():
        raise ReleaseError(f"Authenticode 检查目标无效：{candidate}")
    command_runner = _run if run is None else run
    script = (
        "$signature=Get-AuthenticodeSignature "
        "-LiteralPath $env:QQDIGEST_AUTHENTICODE_PATH;"
        "$thumbprint=if($null -eq $signature.SignerCertificate)"
        "{$null}else{$signature.SignerCertificate.Thumbprint};"
        "[ordered]@{status=$signature.Status.ToString();"
        "signer_thumbprint=$thumbprint}|ConvertTo-Json -Compress"
    )
    authenticode_env = dict(os.environ)
    authenticode_env["QQDIGEST_AUTHENTICODE_PATH"] = str(candidate)
    completed = command_runner(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        capture=True,
        timeout=60,
        env=authenticode_env,
    )
    try:
        value = json.loads((completed.stdout or "").strip())
    except json.JSONDecodeError as exc:
        raise ReleaseError("无法解析 Authenticode 检查结果") from exc
    if not isinstance(value, dict):
        raise ReleaseError("Authenticode 检查结果结构无效")
    status = value.get("status")
    thumbprint = value.get("signer_thumbprint")
    if not isinstance(status, str) or not status:
        raise ReleaseError("Authenticode 检查结果缺少状态")
    if thumbprint is not None and not isinstance(thumbprint, str):
        raise ReleaseError("Authenticode 签名者信息无效")
    return {"status": status, "signer_thumbprint": thumbprint}


def _verify_unsigned_authenticode(
    artifacts: Mapping[str, Path],
    *,
    run: Any | None = None,
) -> str:
    if not artifacts:
        raise ReleaseError("没有可检查的 Authenticode 制品")
    for label, path in sorted(artifacts.items()):
        result = _read_authenticode_status(path, run=run)
        if result != {"status": "NotSigned", "signer_thumbprint": None}:
            raise ReleaseError(
                f"unsigned 发布制品出现非预期 Authenticode 状态：{label}={result['status']}"
            )
    return "unsigned-no-certificate"


def _version(argv: Sequence[str], *, cwd: Path = ROOT) -> str:
    return (_run(argv, cwd=cwd, capture=True).stdout or "").strip().removeprefix("v")


def _requirements_digest() -> str:
    return hashlib.sha256(BUILD_REQUIREMENTS.read_bytes()).hexdigest()


def _venv_python() -> Path:
    return RELEASE_VENV / "Scripts" / "python.exe"


def _ensure_release_venv(lock: Mapping[str, Any]) -> Path:
    if platform.python_version() != lock["python"]:
        raise ReleaseError(
            f"发布 Python 必须是 {lock['python']}，当前是 {platform.python_version()}"
        )
    expected_marker = _requirements_digest()
    python_exe = _venv_python()
    if not python_exe.is_file():
        if RELEASE_VENV.exists():
            if RELEASE_VENV.is_symlink() or not RELEASE_VENV.is_dir():
                raise ReleaseError("发布 venv 路径不是普通目录")
            shutil.rmtree(RELEASE_VENV)
        BUILD.mkdir(parents=True, exist_ok=True)
        _run([sys.executable, "-m", "venv", str(RELEASE_VENV)])
    current_marker = VENV_MARKER.read_text(encoding="ascii").strip() if VENV_MARKER.is_file() else ""
    if current_marker != expected_marker:
        _run(
            [
                str(python_exe),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--timeout",
                "600",
                "--retries",
                "10",
                "--progress-bar",
                "off",
                "--no-deps",
                "--requirement",
                str(BUILD_REQUIREMENTS),
            ],
            timeout=3600,
        )
        _run([str(python_exe), "-m", "pip", "check"], capture=True)
        VENV_MARKER.write_text(expected_marker + "\n", encoding="ascii", newline="\n")
    return python_exe


def _check_node_toolchain(lock: Mapping[str, Any]) -> None:
    actual_node = _version(["node", "--version"])
    actual_pnpm = _version(["pnpm", "--version"])
    if actual_node != lock["node"]:
        raise ReleaseError(f"Node 必须是 {lock['node']}，当前是 {actual_node}")
    if actual_pnpm != lock["pnpm"]:
        raise ReleaseError(f"pnpm 必须是 {lock['pnpm']}，当前是 {actual_pnpm}")
    package = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))
    expected = {
        "electron": lock["electron"],
        "electron-builder": lock["electron_builder"],
        "@electron/fuses": "1.8.0",
    }
    for name, version in expected.items():
        if package.get("devDependencies", {}).get(name) != version:
            raise ReleaseError(f"Electron 构建依赖未精确固定：{name}=={version}")


def _clean_metadata_directory() -> Path:
    target = BUILD / "release-metadata"
    if target.exists():
        if target.is_symlink() or not target.is_dir():
            raise ReleaseError("release-metadata 输出路径不是普通目录")
        shutil.rmtree(target)
    target.mkdir(parents=True)
    return target


def _write_json(path: Path, value: Mapping[str, Any]) -> Path:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _generate_prepackage_metadata(
    *,
    python_exe: Path,
    toolchain: Mapping[str, Any],
    napcat_manifest: Mapping[str, Any],
    sidecar_root: Path,
    napcat_root: Path,
) -> Path:
    output = _clean_metadata_directory()
    official_sbom = output / "python-runtime.cdx.json"
    _run(
        [
            str(python_exe),
            "-m",
            "cyclonedx_py",
            "requirements",
            str(RUNTIME_REQUIREMENTS),
            "--spec-version",
            "1.6",
            "--output-reproducible",
            "--output-format",
            "JSON",
            "--output-file",
            str(official_sbom),
            "--validate",
        ],
        timeout=600,
    )
    build_cyclonedx_sbom(
        requirements_path=RUNTIME_REQUIREMENTS,
        output_path=output / "runtime-components.cdx.json",
        app_version="0.1.0",
        electron_version=toolchain["electron"],
        napcat_manifest=napcat_manifest,
    )
    collect_python_licenses(
        requirements_path=RUNTIME_REQUIREMENTS,
        output_path=output / "python-runtime-licenses.json",
    )
    shutil.copy2(TOOLCHAIN_PATH, output / TOOLCHAIN_PATH.name)

    sidecar_count, sidecar_hash = sha256_tree(sidecar_root)
    napcat_count, napcat_hash = sha256_tree(napcat_root)
    source = napcat_manifest["source"]
    upstream = napcat_manifest["upstream"]
    _write_json(
        output / "build-provenance.json",
        {
            "schema_version": 1,
            "product": "QQ Group Digest",
            "version": "0.1.0",
            "signed": False,
            "signature_status": "unsigned-no-certificate",
            "first_party_license_status": FIRST_PARTY_LICENSE,
            "toolchain": dict(toolchain),
            "napcat": {
                "tag": upstream["tag"],
                "commit": upstream["commit"],
                "source_file_count": source["file_count"],
                "source_tree_sha256": source["tree_sha256"],
                "source_modified": not bool(source["unmodified"]),
                "release_file_count": napcat_count,
                "release_tree_sha256": napcat_hash,
            },
            "sidecar": {
                "format": "pyinstaller-one-folder",
                "file_count": sidecar_count,
                "tree_sha256": sidecar_hash,
            },
            "validation": {
                "windows_11_x64": "pending-package-smoke",
                "windows_10_x64": "not-run-no-machine",
                "code_signature": "not-configured",
                "qr_login": "not-run-requires-interactive-account",
            },
        },
    )
    return output


def _capture_napcat_licenses(metadata_root: Path) -> None:
    result = _run(
        ["pnpm", "licenses", "list", "--prod", "--json", "--long"],
        cwd=BUILD / "napcat-shell",
        capture=True,
        timeout=120,
    )
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ReleaseError("pnpm 未返回有效的 NapCat 许可清单") from exc
    _write_json(metadata_root / "napcat-node-licenses.json", value)


def _verify_packaged_python_licenses(metadata_root: Path) -> None:
    inventory_path = metadata_root / "python-runtime-licenses.json"
    try:
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseError("打包的 Python 许可清单无效") from exc
    packages = inventory.get("packages") if isinstance(inventory, dict) else None
    if not isinstance(packages, list) or not packages:
        raise ReleaseError("打包的 Python 许可清单为空")
    referenced = 0
    for package in packages:
        license_files = package.get("license_files") if isinstance(package, dict) else None
        if not isinstance(license_files, list):
            raise ReleaseError("打包的 Python 许可条目无效")
        for relative in license_files:
            if not isinstance(relative, str) or not relative or "\\" in relative:
                raise ReleaseError("打包的 Python 许可路径无效")
            parsed = PurePosixPath(relative)
            if parsed.is_absolute() or ".." in parsed.parts:
                raise ReleaseError("打包的 Python 许可路径越界")
            candidate = metadata_root.joinpath(*parsed.parts)
            if (
                not candidate.is_file()
                or candidate.is_symlink()
                or candidate.is_junction()
            ):
                raise ReleaseError(f"打包的 Python 许可文件缺失：{relative}")
            referenced += 1
    if referenced == 0:
        raise ReleaseError("打包的 Python 许可清单没有许可文件")


def _verify_unpacked_release(release_root: Path) -> tuple[Path, Path]:
    unpacked = release_root / "win-unpacked"
    executable = unpacked / "QQ Group Digest.exe"
    resources = unpacked / "resources"
    required_files = (
        executable,
        resources / "app.asar",
        resources / "THIRD_PARTY_NOTICES.md",
        resources / "licenses" / "QQ-Group-Digest-LICENSE.txt",
        resources / "licenses" / "NapCat-LICENSE.txt",
        resources / "release-metadata" / "build-provenance.json",
        resources / "release-metadata" / "python-runtime.cdx.json",
        unpacked / "LICENSE.electron.txt",
        unpacked / "LICENSES.chromium.html",
    )
    for path in required_files:
        if not path.is_file() or path.is_symlink() or path.is_junction():
            raise ReleaseError(f"Electron unpacked 产物缺少必要文件：{path}")
    _verify_packaged_python_licenses(resources / "release-metadata")
    validate_sidecar_layout(resources / "sidecar")
    validate_release_root(resources / "napcat")
    _run(
        [
            "node",
            str(DESKTOP / "scripts" / "verify-fuses.cjs"),
            str(executable.resolve()),
        ],
        cwd=DESKTOP,
        capture=True,
    )
    smoke = _run(
        [str(resources / "sidecar" / "qq-digest.exe"), "--help"],
        cwd=resources / "sidecar",
        capture=True,
        timeout=30,
    )
    if "desktop-runtime" not in (smoke.stdout or ""):
        raise ReleaseError("unpacked sidecar --help 输出不完整")
    return unpacked, executable


def _find_installer(release_root: Path) -> Path:
    installers = sorted(release_root.glob("QQ-Group-Digest-Setup-0.1.0-x64.exe"))
    if (
        len(installers) != 1
        or installers[0].is_symlink()
        or installers[0].is_junction()
    ):
        raise ReleaseError("未找到唯一的 NSIS x64 安装器")
    return installers[0]


def _execute_release(python_exe: Path) -> Path:
    toolchain = load_release_lock(TOOLCHAIN_PATH)
    check_build_environment(toolchain, BUILD_REQUIREMENTS)
    _check_node_toolchain(toolchain)
    unsigned_build_env = _unsigned_build_environment()
    napcat_manifest = load_manifest(NAPCAT_MANIFEST_PATH)

    sidecar = build_sidecar(
        spec_path=PACKAGING / "qq-digest.spec",
        output_path=BUILD / "sidecar" / "qq-digest",
        lock_path=TOOLCHAIN_PATH,
        requirements_path=BUILD_REQUIREMENTS,
    )
    napcat = build_napcat(
        source_path=NAPCAT_SOURCE_PATH,
        output_path=BUILD / "napcat-shell",
        manifest=napcat_manifest,
    )
    metadata_root = _generate_prepackage_metadata(
        python_exe=python_exe,
        toolchain=toolchain,
        napcat_manifest=napcat_manifest,
        sidecar_root=sidecar,
        napcat_root=napcat,
    )
    _capture_napcat_licenses(metadata_root)

    _run(["pnpm", "install", "--frozen-lockfile"], cwd=DESKTOP, timeout=1800)
    _run(["pnpm", "test"], cwd=DESKTOP, timeout=300)
    _run(["pnpm", "run", "check"], cwd=DESKTOP, timeout=300)
    _run(
        ["pnpm", "run", "dist"],
        cwd=DESKTOP,
        timeout=3600,
        env=unsigned_build_env,
    )

    release_root = DESKTOP / "release"
    _, executable = _verify_unpacked_release(release_root)
    installer = _find_installer(release_root)
    signature_status = _verify_unsigned_authenticode(
        {"application": executable, "installer": installer}
    )
    public_metadata: dict[str, Path] = {}
    for name in ("python-runtime.cdx.json", "runtime-components.cdx.json"):
        target = release_root / name
        shutil.copy2(metadata_root / name, target)
        public_metadata[name] = target
    shutil.copy2(ROOT / "THIRD_PARTY_NOTICES.md", release_root / "THIRD_PARTY_NOTICES.md")
    source = napcat_manifest["source"]
    upstream = napcat_manifest["upstream"]
    manifest_path = write_release_manifest(
        output_dir=release_root,
        artifacts={
            "installer": installer,
            "python_sbom": public_metadata["python-runtime.cdx.json"],
            "runtime_sbom": public_metadata["runtime-components.cdx.json"],
        },
        toolchain={key: str(value) for key, value in toolchain.items() if key != "schema_version"},
        napcat={
            "tag": upstream["tag"],
            "commit": upstream["commit"],
            "tree_sha256": source["tree_sha256"],
        },
        validation={
            "package_layout": "passed-windows-11-x64",
            "sidecar_help_smoke": "passed-windows-11-x64",
            "electron_fuses": "passed-binary-readback",
            "windows_11_x64": "automated-package-smoke-only",
            "windows_10_x64": "not-run-no-machine",
            "installer_interactive": "not-run",
            "qr_login": "not-run-requires-interactive-account",
            "ollama_live": "not-run",
            "code_signature": signature_status,
        },
        signed=False,
        signature_status=signature_status,
    )
    verify_release_manifest(manifest_path)
    return installer


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 unsigned Windows x64 NSIS 发布包")
    parser.add_argument("--in-build-venv", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if not NAPCAT_SOURCE_PATH.is_dir():
            raise ReleaseError("请按 third_party/README.md 准备 NapCat 源码")
        toolchain = load_release_lock(TOOLCHAIN_PATH)
        if not args.in_build_venv:
            python_exe = _ensure_release_venv(toolchain)
            completed = subprocess.run(
                [str(python_exe), str(Path(__file__).resolve()), "--in-build-venv"],
                cwd=ROOT,
                check=False,
                text=True,
                shell=False,
            )
            return completed.returncode
        if Path(sys.executable).resolve() != _venv_python().resolve():
            raise ReleaseError("内部发布阶段必须在隔离 venv 中运行")
        installer = _execute_release(Path(sys.executable))
    except (OSError, ReleaseError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Windows 发布构建失败：{exc}", file=sys.stderr)
        return 1
    print(f"Windows unsigned NSIS x64 构建完成：{installer}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
