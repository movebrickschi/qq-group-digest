"""Build the Python desktop runtime as a reproducible PyInstaller one-folder tree."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
PACKAGING_ROOT = ROOT / "packaging" / "windows"
Runner = Callable[..., subprocess.CompletedProcess[str]]
_EXPECTED_KEYS = {
    "schema_version",
    "python",
    "pyinstaller",
    "cyclonedx_bom",
    "node",
    "pnpm",
    "electron",
    "electron_builder",
    "platform",
    "arch",
    "target",
}
_STATIC_ASSETS = ("index.html", "app.css", "app.js")


class PackagingError(RuntimeError):
    """The fixed sidecar packaging contract was violated."""


def load_release_lock(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackagingError(f"无法读取发布工具链锁：{path}") from exc
    if not isinstance(value, dict) or set(value) != _EXPECTED_KEYS:
        raise PackagingError("发布工具链锁字段不完整或包含未知字段")
    if value.get("schema_version") != 1:
        raise PackagingError("不支持的发布工具链锁版本")
    for key in _EXPECTED_KEYS - {"schema_version"}:
        if not isinstance(value.get(key), str) or not value[key]:
            raise PackagingError(f"发布工具链锁字段无效：{key}")
    return value


def _parse_requirements(path: Path) -> dict[str, str]:
    requirements: dict[str, str] = {}
    for line_number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "==" not in line or any(token in line for token in (">=", "~=", "*", ";")):
            raise PackagingError(f"构建依赖未精确固定（第 {line_number} 行）")
        name, version = line.split("==", 1)
        if not name.strip() or not version.strip():
            raise PackagingError(f"构建依赖格式无效（第 {line_number} 行）")
        requirements[name.strip()] = version.strip()
    if not requirements:
        raise PackagingError("构建依赖锁为空")
    return requirements


def check_build_environment(
    lock: Mapping[str, Any], requirements_path: Path
) -> None:
    """Require the exact Windows/Python/build-package closure before freezing."""
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise PackagingError("sidecar 只能在 Windows x64 上构建")
    actual_python = platform.python_version()
    if actual_python != lock["python"]:
        raise PackagingError(
            f"Python 版本必须是 {lock['python']}，当前是 {actual_python}"
        )
    for name, expected in _parse_requirements(requirements_path).items():
        try:
            actual = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise PackagingError(f"构建环境缺少固定依赖：{name}=={expected}") from exc
        if actual != expected:
            raise PackagingError(
                f"构建依赖版本不匹配：{name} 必须是 {expected}，当前是 {actual}"
            )


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _assert_no_links(root: Path) -> None:
    if _is_link_or_junction(root):
        raise PackagingError(f"sidecar 目录不能是符号链接或联接：{root}")
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise PackagingError(f"无法检查 sidecar 目录：{current}") from exc
        for entry in entries:
            item = Path(entry.path)
            if _is_link_or_junction(item):
                raise PackagingError(
                    f"sidecar 不能包含符号链接或联接：{item.relative_to(root)}"
                )
            if entry.is_dir(follow_symlinks=False):
                pending.append(item)


def validate_sidecar_layout(sidecar_root: Path) -> Path:
    """Validate the onedir layout consumed by Electron's packaged path contract."""
    root = Path(sidecar_root)
    if not root.is_dir() or _is_link_or_junction(root):
        raise PackagingError(f"sidecar one-folder 目录无效：{root}")
    _assert_no_links(root)
    executable = root / "qq-digest.exe"
    if not executable.is_file() or _is_link_or_junction(executable):
        raise PackagingError("sidecar 缺少 qq-digest.exe")
    static_root = root / "_internal" / "qq_digest" / "static" / "web"
    for name in _STATIC_ASSETS:
        asset = static_root / name
        if not asset.is_file() or _is_link_or_junction(asset):
            raise PackagingError(f"sidecar 缺少 Web 静态资源：{name}")
    return root


def _publish_directory(source: Path, destination: Path) -> Path:
    destination = Path(destination)
    if _is_link_or_junction(destination):
        raise PackagingError("sidecar 输出路径不能是符号链接或联接")
    destination = destination.resolve()
    if destination in {ROOT, ROOT.parent, Path(destination.anchor)}:
        raise PackagingError(f"拒绝覆盖不安全的 sidecar 输出：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent)
    )
    try:
        shutil.copytree(source, staging, dirs_exist_ok=True)
        validate_sidecar_layout(staging)
        if destination.exists():
            if _is_link_or_junction(destination) or not destination.is_dir():
                raise PackagingError("sidecar 输出路径必须是普通目录")
            shutil.rmtree(destination)
        staging.replace(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return validate_sidecar_layout(destination)


def build_sidecar(
    *,
    spec_path: Path,
    output_path: Path,
    lock_path: Path,
    requirements_path: Path,
    runner: Runner = subprocess.run,
) -> Path:
    lock = load_release_lock(lock_path)
    check_build_environment(lock, requirements_path)
    spec_path = Path(spec_path).resolve()
    if not spec_path.is_file() or spec_path.is_symlink():
        raise PackagingError(f"PyInstaller spec 无效：{spec_path}")
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="qq-digest-sidecar-", dir=output_path.parent
    ) as temp:
        temp_root = Path(temp)
        dist_path = temp_root / "dist"
        work_path = temp_root / "work"
        argv = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(dist_path),
            "--workpath",
            str(work_path),
            str(spec_path),
        ]
        completed = runner(
            argv,
            cwd=ROOT,
            env={**os.environ, "PYTHONHASHSEED": "0", "SOURCE_DATE_EPOCH": "0"},
            check=False,
            text=True,
            shell=False,
        )
        if completed.returncode != 0:
            raise PackagingError(f"PyInstaller 构建失败（{completed.returncode}）")
        built = validate_sidecar_layout(dist_path / "qq-digest")
        result = _publish_directory(built, output_path)

    smoke = runner(
        [str(result / "qq-digest.exe"), "--help"],
        cwd=result,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        shell=False,
        timeout=30,
    )
    if smoke.returncode != 0 or "desktop-runtime" not in (smoke.stdout or ""):
        raise PackagingError("sidecar --help 烟测失败")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 QQ Digest PyInstaller one-folder sidecar")
    parser.add_argument("--spec", type=Path, default=PACKAGING_ROOT / "qq-digest.spec")
    parser.add_argument(
        "--output", type=Path, default=ROOT / "build" / "sidecar" / "qq-digest"
    )
    parser.add_argument(
        "--toolchain", type=Path, default=PACKAGING_ROOT / "release-toolchain.json"
    )
    parser.add_argument(
        "--requirements",
        type=Path,
        default=PACKAGING_ROOT / "requirements-build.lock",
    )
    args = parser.parse_args(argv)
    try:
        output = build_sidecar(
            spec_path=args.spec,
            output_path=args.output,
            lock_path=args.toolchain,
            requirements_path=args.requirements,
        )
    except (OSError, PackagingError, subprocess.SubprocessError) as exc:
        print(f"sidecar 构建失败：{exc}", file=sys.stderr)
        return 1
    print(f"sidecar one-folder 构建完成：{output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
