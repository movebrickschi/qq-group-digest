"""Build the pinned NapCat shell into a complete, self-contained release root."""

from __future__ import annotations

import argparse
import errno
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.verify_napcat_source import (  # noqa: E402
    ManifestError,
    load_manifest,
    verify_source_tree,
)

Runner = Callable[..., subprocess.CompletedProcess[str]]
_FORBIDDEN_SHELL_TOKENS = {"|", "||", "&", "&&", ";", ">", ">>", "<"}
_PRODUCTION_INSTALL = [
    "pnpm",
    "install",
    "--prod",
    "--frozen-lockfile",
    "--ignore-scripts",
    "--config.node-linker=hoisted",
]
_REQUIRED_FILES = (
    "NapCatWinBootMain.exe",
    "NapCatWinBootHook.dll",
    "napcat.mjs",
    "worker/conoutSocketWorker.mjs",
    "config/napcat.json",
    "package.json",
    "node_modules/express/package.json",
    "node_modules/ws/package.json",
)
_REQUIRED_NONEMPTY_DIRS = ("native", "static")
_LOADER_FILES = ("NapCatWinBootMain.exe", "NapCatWinBootHook.dll")


class BuildError(RuntimeError):
    """The pinned toolchain or NapCat source build contract was violated."""


def command_argv(command: str) -> list[str]:
    """Convert a manifest command to argv while refusing shell syntax."""
    if not isinstance(command, str) or not command.strip():
        raise BuildError("NapCat 构建命令必须是非空字符串")
    try:
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        raise BuildError(f"NapCat 构建命令无法解析：{command!r}") from exc
    if not argv or any(token in _FORBIDDEN_SHELL_TOKENS for token in argv):
        raise BuildError(f"NapCat 构建命令不能使用 shell 运算符：{command!r}")
    if argv[0] != "pnpm":
        raise BuildError(f"NapCat 构建命令只允许固定的 pnpm 入口：{command!r}")
    return argv


def _invoke_runner(
    argv: list[str], runner: Runner, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    """Run without a shell, retrying the Windows command shim by absolute path."""
    try:
        return runner(argv, **kwargs)
    except FileNotFoundError:
        if os.name != "nt" or Path(argv[0]).suffix:
            raise
        shim = shutil.which(f"{argv[0]}.cmd")
        if shim is None:
            raise
        return runner([shim, *argv[1:]], **kwargs)


def _capture_version(argv: list[str], runner: Runner) -> str:
    try:
        completed = _invoke_runner(
            argv,
            runner,
            check=False,
            capture_output=True,
            text=True,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise BuildError(f"找不到构建工具：{argv[0]}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "未知错误").strip()
        raise BuildError(f"无法读取 {argv[0]} 版本：{detail}")
    return (completed.stdout or "").strip().removeprefix("v")


def check_toolchain(
    manifest: Mapping[str, Any], *, runner: Runner = subprocess.run
) -> None:
    """Require exact Node and pnpm versions from the lock manifest."""
    build = manifest.get("build")
    if not isinstance(build, dict):
        raise BuildError("NapCat 锁定清单缺少 build 对象")

    expected_node = build.get("node")
    expected_pnpm = build.get("pnpm")
    actual_node = _capture_version(["node", "--version"], runner)
    actual_pnpm = _capture_version(["pnpm", "--version"], runner)

    if actual_node != expected_node:
        raise BuildError(
            f"Node 版本必须是 {expected_node}，当前是 {actual_node or '未知'}"
        )
    if actual_pnpm != expected_pnpm:
        raise BuildError(
            f"pnpm 版本必须是 {expected_pnpm}，当前是 {actual_pnpm or '未知'}"
        )


def build_environment(
    manifest: Mapping[str, Any], base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Create the deterministic environment used by all upstream build steps."""
    upstream = manifest.get("upstream")
    if not isinstance(upstream, dict) or not isinstance(upstream.get("tag"), str):
        raise BuildError("NapCat 锁定清单缺少 upstream.tag")
    tag = upstream["tag"]
    version = tag[1:] if tag.startswith("v") else tag
    if not version:
        raise BuildError("NapCat tag 不能是空版本号")

    env = dict(os.environ if base is None else base)
    env.update(
        {
            "CI": "1",
            "NAPCAT_VERSION": version,
            "SOURCE_DATE_EPOCH": "0",
        }
    )
    return env


def _build_commands(manifest: Mapping[str, Any]) -> list[list[str]]:
    build = manifest.get("build")
    if not isinstance(build, dict) or not isinstance(build.get("commands"), list):
        raise BuildError("NapCat 锁定清单缺少 build.commands")
    return [command_argv(command) for command in build["commands"]]


def _run_build_command(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    runner: Runner,
) -> None:
    try:
        completed = _invoke_runner(
            argv,
            runner,
            cwd=cwd,
            env=dict(env),
            check=False,
            text=True,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise BuildError(f"找不到构建工具：{argv[0]}") from exc
    if completed.returncode != 0:
        raise BuildError(
            f"NapCat 构建命令失败（{completed.returncode}）：{' '.join(argv)}"
        )


def _is_link_or_junction(path: Path) -> bool:
    """Treat every reparse-point directory as unsafe release input/output."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _assert_no_links(root: Path) -> None:
    if _is_link_or_junction(root):
        raise BuildError(f"NapCat 发布目录不能是符号链接或联接：{root}")
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise BuildError(f"无法检查 NapCat 发布目录：{current}") from exc
        for entry in entries:
            item = Path(entry.path)
            if _is_link_or_junction(item):
                raise BuildError(
                    f"NapCat 发布产物不能包含符号链接或联接：{item.relative_to(root)}"
                )
            if entry.is_dir(follow_symlinks=False):
                pending.append(item)


def _retry_filesystem_operation(
    operation: Callable[[], Any],
    *,
    attempts: int = 12,
    delay_seconds: float = 0.1,
    sleeper: Callable[[float], None] = time.sleep,
) -> Any:
    """Retry only transient Windows-style directory lock failures."""
    if attempts < 1 or delay_seconds < 0:
        raise ValueError("文件系统重试参数无效")
    retryable_errnos = {errno.EACCES, errno.EBUSY, errno.ENOTEMPTY}
    retryable_winerrors = {5, 32, 145}
    for attempt in range(attempts):
        try:
            return operation()
        except OSError as exc:
            retryable = (
                exc.errno in retryable_errnos
                or getattr(exc, "winerror", None) in retryable_winerrors
            )
            if not retryable or attempt + 1 >= attempts:
                raise
            sleeper(delay_seconds * (attempt + 1))
    raise AssertionError("unreachable")


def _replace_path_with_retry(source: Path, destination: Path) -> None:
    _retry_filesystem_operation(lambda: source.replace(destination))


def _remove_tree_with_retry(path: Path) -> None:
    def remove() -> None:
        if path.exists():
            shutil.rmtree(path)

    _retry_filesystem_operation(remove)


def validate_release_root(release_root: Path) -> Path:
    """Validate the exact minimum layout consumed by ``NapCatLaunchPlan``."""
    root = Path(release_root)
    if not root.is_dir() or _is_link_or_junction(root):
        raise BuildError(f"NapCat 发布目录无效：{root}")
    _assert_no_links(root)
    for relative in _REQUIRED_FILES:
        candidate = root / relative
        if not candidate.is_file() or _is_link_or_junction(candidate):
            raise BuildError(f"NapCat 发布目录缺少必要文件：{relative}")
    for relative in _REQUIRED_NONEMPTY_DIRS:
        candidate = root / relative
        if (
            not candidate.is_dir()
            or _is_link_or_junction(candidate)
            or not any(candidate.iterdir())
        ):
            raise BuildError(f"NapCat 发布目录缺少必要资源：{relative}")
    return root


def _replace_generated_output(source: Path, destination: Path) -> Path:
    """Publish a validated directory with same-volume swap and rollback."""
    source = validate_release_root(source)
    destination = Path(destination)
    if _is_link_or_junction(destination):
        raise BuildError(f"输出路径不能是符号链接或联接：{destination}")
    destination = destination.resolve()
    if destination in {ROOT, ROOT.parent, Path(destination.anchor)}:
        raise BuildError(f"拒绝覆盖不安全的输出目录：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if _is_link_or_junction(destination.parent):
        raise BuildError(f"输出父目录不能是符号链接或联接：{destination.parent}")
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent)
    )
    backup = destination.parent / f".{destination.name}-old-{uuid.uuid4().hex}"
    moved_old = False
    try:
        shutil.copytree(source, staging, dirs_exist_ok=True)
        validate_release_root(staging)
        if destination.exists():
            if _is_link_or_junction(destination) or not destination.is_dir():
                raise BuildError(f"输出路径必须是普通目录：{destination}")
            _replace_path_with_retry(destination, backup)
            moved_old = True
        try:
            _replace_path_with_retry(staging, destination)
        except Exception as publish_error:
            if moved_old and backup.exists() and not destination.exists():
                try:
                    _replace_path_with_retry(backup, destination)
                except Exception as rollback_error:
                    raise BuildError("NapCat 发布失败且无法恢复旧输出") from rollback_error
            raise publish_error
        if backup.exists():
            _remove_tree_with_retry(backup)
        validate_release_root(destination)
    finally:
        if staging.exists():
            _remove_tree_with_retry(staging)
        if backup.exists():
            _remove_tree_with_retry(backup)
    return destination


def write_production_lockfile(source_lock: Path, output_lock: Path) -> int:
    """Prune a pnpm v9 workspace lock to the root production dependency closure."""
    import yaml

    try:
        document = yaml.safe_load(Path(source_lock).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BuildError("无法解析 NapCat 固定 pnpm 锁") from exc
    if not isinstance(document, dict) or document.get("lockfileVersion") != "9.0":
        raise BuildError("NapCat pnpm 锁版本必须是 9.0")
    importers = document.get("importers")
    packages = document.get("packages")
    snapshots = document.get("snapshots")
    if not all(isinstance(value, dict) for value in (importers, packages, snapshots)):
        raise BuildError("NapCat pnpm 锁缺少 importers/packages/snapshots")
    root_importer = importers.get(".")
    if not isinstance(root_importer, dict):
        raise BuildError("NapCat pnpm 锁缺少根 importer")
    root_dependencies = root_importer.get("dependencies")
    if not isinstance(root_dependencies, dict) or set(root_dependencies) != {"express", "ws"}:
        raise BuildError("NapCat 根生产依赖必须精确为 express 与 ws")

    pending: list[str] = []
    for name, declaration in root_dependencies.items():
        if not isinstance(declaration, dict) or not isinstance(declaration.get("version"), str):
            raise BuildError(f"NapCat 生产依赖锁定无效：{name}")
        pending.append(f"{name}@{declaration['version']}")

    selected_snapshots: set[str] = set()
    selected_packages: set[str] = set()
    while pending:
        snapshot_key = pending.pop()
        if snapshot_key in selected_snapshots:
            continue
        snapshot = snapshots.get(snapshot_key)
        if not isinstance(snapshot, dict):
            raise BuildError(f"NapCat 生产依赖 snapshot 缺失：{snapshot_key}")
        package_key = snapshot_key.split("(", 1)[0]
        if package_key not in packages:
            raise BuildError(f"NapCat 生产依赖 package 缺失：{package_key}")
        selected_snapshots.add(snapshot_key)
        selected_packages.add(package_key)
        for section in ("dependencies", "optionalDependencies"):
            dependencies = snapshot.get(section, {})
            if not isinstance(dependencies, dict):
                raise BuildError(f"NapCat snapshot 字段无效：{snapshot_key}/{section}")
            for name, version in dependencies.items():
                if not isinstance(name, str) or not isinstance(version, str):
                    raise BuildError(f"NapCat snapshot 依赖无效：{snapshot_key}")
                if version.startswith(("link:", "file:", "workspace:")):
                    raise BuildError(f"NapCat 生产依赖不能包含工作区链接：{name}")
                pending.append(f"{name}@{version}")

    pruned = {
        "lockfileVersion": document["lockfileVersion"],
        "settings": document.get("settings", {}),
        "importers": {".": {"dependencies": root_dependencies}},
        "packages": {key: packages[key] for key in sorted(selected_packages)},
        "snapshots": {key: snapshots[key] for key in sorted(selected_snapshots)},
    }
    output_lock.write_text(
        yaml.safe_dump(pruned, allow_unicode=True, sort_keys=False, width=10_000),
        encoding="utf-8",
        newline="\n",
    )
    return len(selected_snapshots)


def _assemble_release_root(
    workspace: Path,
    shell_dist: Path,
    dependency_root: Path,
    *,
    env: Mapping[str, str],
    runner: Runner,
) -> None:
    """Add the loader and standalone lock-resolved production dependencies."""
    import json

    loader_root = workspace / "packages" / "napcat-shell-loader"
    for name in _LOADER_FILES:
        source = loader_root / name
        if not source.is_file() or source.is_symlink():
            raise BuildError(f"NapCat loader 缺少必要文件：{name}")
        shutil.copy2(source, shell_dist / name)

    source_package = workspace / "package.json"
    source_lock = workspace / "pnpm-lock.yaml"
    for source in (source_package, source_lock):
        if not source.is_file() or source.is_symlink():
            raise BuildError(f"NapCat 源码缺少固定依赖文件：{source.name}")
    try:
        package = json.loads(source_package.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BuildError("NapCat 根 package.json 无效") from exc
    dependencies = package.get("dependencies")
    if not isinstance(dependencies, dict) or set(dependencies) != {"express", "ws"}:
        raise BuildError("NapCat 根 package.json 生产依赖必须精确为 express 与 ws")

    dependency_root.mkdir(parents=True)
    runtime_package = {
        "name": "napcat-runtime-dependencies",
        "version": str(package.get("version", "0.0.0")),
        "private": True,
        "dependencies": dependencies,
    }
    (dependency_root / "package.json").write_text(
        json.dumps(runtime_package, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    pruned_lock = dependency_root / "pnpm-lock.yaml"
    dependency_count = write_production_lockfile(source_lock, pruned_lock)
    if dependency_count < 2 or dependency_count > 200:
        raise BuildError(f"NapCat 生产依赖闭包大小异常：{dependency_count}")
    _run_build_command(
        list(_PRODUCTION_INSTALL), cwd=dependency_root, env=env, runner=runner
    )
    installed_modules = dependency_root / "node_modules"
    for package_name in ("express", "ws"):
        if not (installed_modules / package_name / "package.json").is_file():
            raise BuildError(f"NapCat 生产依赖安装不完整：{package_name}")
    target_modules = shell_dist / "node_modules"
    if target_modules.exists():
        if target_modules.is_symlink() or not target_modules.is_dir():
            raise BuildError("NapCat Shell node_modules 不是普通目录")
        shutil.rmtree(target_modules)
    shutil.copytree(installed_modules, target_modules, symlinks=False)
    shutil.copy2(pruned_lock, shell_dist / "pnpm-lock.yaml")
    validate_release_root(shell_dist)


def build_napcat(
    *,
    source_path: Path,
    output_path: Path,
    manifest: Mapping[str, Any],
    runner: Runner = subprocess.run,
) -> Path:
    """Verify, copy, build and atomically export a complete NapCat release root."""
    source_path = Path(source_path).resolve()
    output_path = Path(output_path)
    verify_source_tree(source_path, manifest)
    check_toolchain(manifest, runner=runner)
    commands = _build_commands(manifest)
    env = build_environment(manifest)

    with tempfile.TemporaryDirectory(
        prefix="qq-digest-napcat-build-", ignore_cleanup_errors=True
    ) as temp:
        temp_root = Path(temp)
        workspace = temp_root / "source"
        dependency_root = temp_root / "production-dependencies"
        shutil.copytree(source_path, workspace)
        for argv in commands:
            _run_build_command(argv, cwd=workspace, env=env, runner=runner)

        shell_dist = workspace / "packages" / "napcat-shell" / "dist"
        if not shell_dist.is_dir() or shell_dist.is_symlink():
            raise BuildError(f"NapCat 构建未产生 Shell dist：{shell_dist}")
        _assemble_release_root(
            workspace,
            shell_dist,
            dependency_root,
            env=env,
            runner=runner,
        )
        return _replace_generated_output(shell_dist, output_path)


def _default_paths() -> tuple[Path, Path, Path]:
    return (
        ROOT / "third_party" / "napcat.lock.json",
        ROOT / "third_party" / "napcat",
        ROOT / "build" / "napcat-shell",
    )


def main(argv: Sequence[str] | None = None) -> int:
    default_manifest, default_source, default_output = _default_paths()
    parser = argparse.ArgumentParser(description="使用固定工具链构建完整 NapCat 发布根")
    parser.add_argument("--manifest", type=Path, default=default_manifest)
    parser.add_argument("--source", type=Path, default=default_source)
    parser.add_argument("--output", type=Path, default=default_output)
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="只校验本地的上游源码快照，不检查工具链、不安装依赖",
    )
    args = parser.parse_args(argv)

    try:
        manifest = load_manifest(args.manifest)
        result = verify_source_tree(args.source, manifest)
        if args.verify_only:
            print(
                "NapCat 源码校验通过："
                f"{result.file_count} files, sha256={result.tree_sha256}"
            )
            return 0
        output = build_napcat(
            source_path=args.source,
            output_path=args.output,
            manifest=manifest,
        )
    except (BuildError, ManifestError, OSError) as exc:
        print(f"NapCat 构建失败：{exc}", file=sys.stderr)
        return 1

    print(f"NapCat 完整发布根构建完成：{output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
