"""Windows desktop storage layout and safe legacy-project migration."""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

APP_DIRECTORY_NAME = "QQDigest"
_COPY_CHUNK_SIZE = 1024 * 1024


class DesktopPathError(RuntimeError):
    """Desktop storage roots or a legacy migration input are unsafe."""


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


@dataclass(frozen=True)
class DesktopPaths:
    """All persistent and ephemeral roots owned by the desktop application."""

    roaming_root: Path
    local_root: Path
    config_file: Path
    data_dir: Path
    logs_dir: Path
    runtime_dir: Path
    napcat_dir: Path

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> "DesktopPaths":
        env = os.environ if environment is None else environment
        roaming = _required_absolute_env_path(env, "APPDATA")
        local = _required_absolute_env_path(env, "LOCALAPPDATA")
        roaming_root = roaming / APP_DIRECTORY_NAME
        local_root = local / APP_DIRECTORY_NAME
        return cls(
            roaming_root=roaming_root,
            local_root=local_root,
            config_file=roaming_root / "config.yaml",
            data_dir=local_root / "data",
            logs_dir=local_root / "logs",
            runtime_dir=local_root / "runtime",
            napcat_dir=local_root / "napcat",
        )

    def ensure_directories(self) -> None:
        """Create application-owned directories without creating config.yaml."""
        for directory in (
            self.roaming_root,
            self.local_root,
            self.data_dir,
            self.logs_dir,
            self.runtime_dir,
            self.napcat_dir,
        ):
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise DesktopPathError(f"无法创建桌面目录 {directory}：{exc}") from exc
            if not directory.is_dir() or _is_link_or_junction(directory):
                raise DesktopPathError(
                    f"桌面路径不是普通目录或是联接：{directory}"
                )


@dataclass(frozen=True)
class MigrationResult:
    config_copied: bool
    data_files_copied: int
    already_present: int
    conflicts: tuple[str, ...]


def _required_absolute_env_path(env: Mapping[str, str], name: str) -> Path:
    raw = env.get(name)
    if not isinstance(raw, str) or not raw.strip():
        raise DesktopPathError(f"缺少 Windows 环境变量 {name}")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise DesktopPathError(f"{name} 必须是绝对路径：{raw}")
    return path


def _assert_no_layout_overlap(legacy_root: Path, paths: DesktopPaths) -> None:
    source = legacy_root.resolve(strict=False)
    destinations = (
        paths.roaming_root.resolve(strict=False),
        paths.local_root.resolve(strict=False),
    )
    for destination in destinations:
        if source == destination or source.is_relative_to(destination) or destination.is_relative_to(source):
            raise DesktopPathError(
                f"旧项目目录与桌面数据目录不能互相包含：{source} / {destination}"
            )


def _collect_legacy_data_files(data_root: Path) -> list[Path]:
    if not data_root.exists():
        return []
    if _is_link_or_junction(data_root):
        raise DesktopPathError(f"旧数据目录不能是符号链接或联接：{data_root}")
    if not data_root.is_dir():
        raise DesktopPathError(f"旧数据路径不是目录：{data_root}")

    files: list[Path] = []
    pending = [data_root]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise DesktopPathError(f"无法检查旧数据目录：{current}") from exc
        for entry in entries:
            path = Path(entry.path)
            if _is_link_or_junction(path):
                raise DesktopPathError(f"旧数据中不允许符号链接或联接：{path}")
            if entry.is_dir(follow_symlinks=False):
                pending.append(path)
            elif entry.is_file(follow_symlinks=False):
                files.append(path)
            else:
                raise DesktopPathError(f"旧数据中存在非普通文件：{path}")
    return sorted(files, key=lambda path: path.relative_to(data_root).as_posix())


def _files_equal(left: Path, right: Path) -> bool:
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        with left.open("rb") as left_file, right.open("rb") as right_file:
            while True:
                left_chunk = left_file.read(_COPY_CHUNK_SIZE)
                right_chunk = right_file.read(_COPY_CHUNK_SIZE)
                if left_chunk != right_chunk:
                    return False
                if not left_chunk:
                    return True
    except OSError:
        return False


def _copy_without_overwrite(source: Path, destination: Path) -> str:
    """Return ``copied``, ``same``, or ``conflict`` without replacing a target."""
    if destination.exists() or _is_link_or_junction(destination):
        if _is_link_or_junction(destination) or not destination.is_file():
            return "conflict"
        return "same" if _files_equal(source, destination) else "conflict"

    destination.parent.mkdir(parents=True, exist_ok=True)
    if _is_link_or_junction(destination.parent):
        raise DesktopPathError(f"迁移目标父目录不能是符号链接或联接：{destination.parent}")
    temporary = destination.with_name(
        f".{destination.name}.qqdigest-migrate-{uuid.uuid4().hex}.tmp"
    )
    try:
        shutil.copy2(source, temporary, follow_symlinks=False)
        with temporary.open("r+b") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # A hard link publishes the fully copied file atomically and fails if a
            # concurrent process created the destination in the meantime.
            os.link(temporary, destination)
        except FileExistsError:
            return "same" if _files_equal(source, destination) else "conflict"
        except OSError as exc:
            raise DesktopPathError(f"无法迁移 {source} 到 {destination}：{exc}") from exc
        return "copied"
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def migrate_legacy_layout(
    legacy_root: Path,
    paths: DesktopPaths,
) -> MigrationResult:
    """Copy legacy ``config.yaml`` and ``data/`` without overwriting user data."""
    legacy_root = Path(legacy_root)
    if _is_link_or_junction(legacy_root):
        raise DesktopPathError(f"旧项目目录不能是符号链接或联接：{legacy_root}")
    if not legacy_root.is_dir():
        raise DesktopPathError(f"旧项目目录不存在：{legacy_root}")
    _assert_no_layout_overlap(legacy_root, paths)

    legacy_config = legacy_root / "config.yaml"
    if _is_link_or_junction(legacy_config):
        raise DesktopPathError(f"旧配置不能是符号链接或联接：{legacy_config}")
    if legacy_config.exists() and not legacy_config.is_file():
        raise DesktopPathError(f"旧配置不是普通文件：{legacy_config}")
    legacy_data = legacy_root / "data"
    data_files = _collect_legacy_data_files(legacy_data)

    paths.ensure_directories()
    config_copied = False
    copied = 0
    already_present = 0
    conflicts: list[str] = []

    if legacy_config.is_file():
        outcome = _copy_without_overwrite(legacy_config, paths.config_file)
        if outcome == "copied":
            config_copied = True
        elif outcome == "same":
            already_present += 1
        else:
            conflicts.append("config.yaml")

    for source in data_files:
        relative = source.relative_to(legacy_data)
        destination = paths.data_dir / relative
        outcome = _copy_without_overwrite(source, destination)
        label = f"data/{relative.as_posix()}"
        if outcome == "copied":
            copied += 1
        elif outcome == "same":
            already_present += 1
        else:
            conflicts.append(label)

    return MigrationResult(
        config_copied=config_copied,
        data_files_copied=copied,
        already_present=already_present,
        conflicts=tuple(conflicts),
    )
