"""Verify the vendored NapCat source snapshot against its lock manifest.

The digest deliberately covers relative paths and raw file bytes only. Git does not
track empty directories, and executable bits are not portable across Windows
checkouts, so neither is part of this cross-platform source identity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping

_DIGEST_DOMAIN = b"qq-digest-napcat-source-tree-v1\0"
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_AUTHORIZATION_SCOPE = {
    "public-source-redistribution",
    "source-build-and-integration",
    "windows-installer-redistribution",
    "non-commercial-use",
}


class ManifestError(RuntimeError):
    """The lock manifest or vendored source violates the supply-chain contract."""


@dataclass(frozen=True)
class VerificationResult:
    tree_sha256: str
    file_count: int


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _iter_files(root: Path) -> Iterator[Path]:
    """Yield regular files in canonical path order without following reparse points."""
    if _is_link_or_junction(root):
        raise ManifestError(f"源码根目录不能是符号链接或联接：{root}")
    if not root.is_dir():
        raise ManifestError(f"NapCat 源码目录不存在：{root}")

    files: list[Path] = []
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise ManifestError(f"无法检查源码目录：{current}") from exc
        for entry in entries:
            path = Path(entry.path)
            if _is_link_or_junction(path):
                raise ManifestError(f"源码树中不允许符号链接或联接：{path}")
            if entry.name == ".git":
                raise ManifestError(f"源码快照不能包含 Git 元数据：{path}")
            if entry.is_dir(follow_symlinks=False):
                pending.append(path)
            elif entry.is_file(follow_symlinks=False):
                files.append(path)
            else:
                raise ManifestError(f"源码树中存在非普通文件：{path}")

    yield from sorted(files, key=lambda path: path.relative_to(root).as_posix())


def calculate_tree_digest(root: Path) -> tuple[str, int]:
    """Return the deterministic SHA-256 and regular-file count for ``root``."""
    root = Path(root)
    digest = hashlib.sha256(_DIGEST_DOMAIN)
    count = 0

    for path in _iter_files(root):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        size = path.stat().st_size
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(size.to_bytes(8, "big"))
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        count += 1

    return digest.hexdigest(), count


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ManifestError(f"{label} 必须是 JSON 对象")
    return value


def _validate_manifest(data: Mapping[str, Any]) -> None:
    expected_root_keys = {
        "authorization",
        "build",
        "license",
        "name",
        "schema_version",
        "source",
        "upstream",
    }
    if set(data) != expected_root_keys:
        raise ManifestError("NapCat 锁定清单根字段不完整或包含未知字段")
    if data.get("schema_version") != 1:
        raise ManifestError("不支持的 NapCat 锁定清单版本")
    if data.get("name") != "NapCatQQ":
        raise ManifestError("NapCat 锁定清单项目名无效")

    upstream = _require_mapping(data.get("upstream"), "upstream")
    if set(upstream) != {
        "archive_sha256",
        "commit",
        "release_url",
        "repository",
        "source_archive",
        "tag",
    }:
        raise ManifestError("upstream 字段不完整或包含未知字段")
    for key in ("repository", "tag", "commit", "release_url", "source_archive"):
        if not isinstance(upstream.get(key), str) or not upstream[key]:
            raise ManifestError(f"upstream.{key} 必须是非空字符串")
    commit = upstream["commit"]
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ManifestError("upstream.commit 必须是完整的 40 位小写 Git 提交哈希")
    tag = upstream["tag"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ManifestError("upstream.tag 必须是稳定语义版本 tag")
    if upstream["repository"] != "https://github.com/NapNeko/NapCatQQ.git":
        raise ManifestError("upstream.repository 不是固定 NapCat 上游")
    if upstream["release_url"] != f"https://github.com/NapNeko/NapCatQQ/releases/tag/{tag}":
        raise ManifestError("upstream.release_url 与 tag 不一致")
    if upstream["source_archive"] != f"https://codeload.github.com/NapNeko/NapCatQQ/tar.gz/{commit}":
        raise ManifestError("upstream.source_archive 与 commit 不一致")
    if not isinstance(upstream.get("archive_sha256"), str) or not _SHA256_PATTERN.fullmatch(
        upstream["archive_sha256"]
    ):
        raise ManifestError("upstream.archive_sha256 必须是 64 位小写 SHA-256")

    source = _require_mapping(data.get("source"), "source")
    if set(source) != {"file_count", "path", "tree_sha256", "unmodified"}:
        raise ManifestError("source 字段不完整或包含未知字段")
    if source.get("path") != "third_party/napcat" or source.get("unmodified") is not True:
        raise ManifestError("NapCat 源码必须位于固定路径且保持未修改")
    if not isinstance(source.get("file_count"), int) or source["file_count"] < 1:
        raise ManifestError("source.file_count 必须是正整数")
    if not isinstance(source.get("tree_sha256"), str) or not _SHA256_PATTERN.fullmatch(
        source["tree_sha256"]
    ):
        raise ManifestError("source.tree_sha256 必须是 64 位小写 SHA-256")

    license_info = _require_mapping(data.get("license"), "license")
    if set(license_info) != {"commercial_use", "name", "path", "spdx"}:
        raise ManifestError("license 字段不完整或包含未知字段")
    if license_info.get("spdx") != "LicenseRef-NapCat-Limited-Redistribution":
        raise ManifestError("NapCat 必须使用项目登记的非标准许可证标识")
    if license_info.get("commercial_use") is not False:
        raise ManifestError("NapCat 商业使用标志必须保持 false")
    if license_info.get("name") != "Limited Redistribution License for NapCat":
        raise ManifestError("NapCat 许可证名称无效")
    license_path = license_info.get("path")
    if not isinstance(license_path, str) or not license_path:
        raise ManifestError("license.path 必须是非空相对路径")
    pure_license_path = PurePosixPath(license_path)
    if (
        pure_license_path.is_absolute()
        or ".." in pure_license_path.parts
        or pure_license_path != PurePosixPath("LICENSE")
    ):
        raise ManifestError("license.path 必须是源码根内固定的 LICENSE")

    authorization = _require_mapping(data.get("authorization"), "authorization")
    if set(authorization) != {"evidence", "scope", "status"}:
        raise ManifestError("authorization 字段不完整或包含未知字段")
    if authorization.get("status") != "confirmed-by-project-owner":
        raise ManifestError("尚未确认 NapCat 再分发授权")
    if authorization.get("evidence") != "retained-private-by-project-owner":
        raise ManifestError("NapCat 授权证据状态无效")
    scope = authorization.get("scope")
    if not isinstance(scope, list) or set(scope) != _REQUIRED_AUTHORIZATION_SCOPE:
        raise ManifestError("NapCat 授权范围不完整")

    build = _require_mapping(data.get("build"), "build")
    if set(build) != {"commands", "node", "pnpm"}:
        raise ManifestError("build 字段不完整或包含未知字段")
    if not re.fullmatch(r"\d+\.\d+\.\d+", str(build.get("node", ""))):
        raise ManifestError("build.node 版本无效")
    if not re.fullmatch(r"\d+\.\d+\.\d+", str(build.get("pnpm", ""))):
        raise ManifestError("build.pnpm 版本无效")
    commands = build.get("commands")
    if (
        not isinstance(commands, list)
        or not commands
        or not all(isinstance(command, str) and command.strip() for command in commands)
    ):
        raise ManifestError("build.commands 必须是非空字符串列表")


def load_manifest(path: Path) -> dict[str, Any]:
    """Load and validate a NapCat source lock manifest."""
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"无法读取 NapCat 锁定清单 {path}：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"NapCat 锁定清单不是合法 JSON：{exc}") from exc

    manifest = dict(_require_mapping(data, "清单根节点"))
    _validate_manifest(manifest)
    return manifest


def verify_source_tree(
    source_path: Path, manifest: Mapping[str, Any]
) -> VerificationResult:
    """Verify license presence, file count, and content digest for the snapshot."""
    _validate_manifest(manifest)
    source_path = Path(source_path)
    if not source_path.is_dir():
        raise ManifestError(f"NapCat 源码目录缺失：{source_path}。获取方式见 third_party/README.md")
    license_path = source_path.joinpath(*PurePosixPath(manifest["license"]["path"]).parts)
    if not license_path.is_file() or _is_link_or_junction(license_path):
        raise ManifestError(f"NapCat 源码快照缺少普通许可证文件：{license_path}")
    if (source_path / ".git").exists():
        raise ManifestError("NapCat 源码快照不能包含 .git")

    actual_digest, actual_count = calculate_tree_digest(source_path)
    expected = manifest["source"]
    if actual_count != expected["file_count"]:
        raise ManifestError(
            "NapCat 源码文件数不匹配："
            f"期望 {expected['file_count']}，实际 {actual_count}"
        )
    if actual_digest != expected["tree_sha256"]:
        raise ManifestError(
            "NapCat 源码摘要不匹配："
            f"期望 {expected['tree_sha256']}，实际 {actual_digest}"
        )
    return VerificationResult(tree_sha256=actual_digest, file_count=actual_count)


def _default_paths() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parent.parent
    return root / "third_party" / "napcat.lock.json", root / "third_party" / "napcat"


def main(argv: list[str] | None = None) -> int:
    default_manifest, default_source = _default_paths()
    parser = argparse.ArgumentParser(description="校验固定的 NapCat 上游源码快照")
    parser.add_argument("--manifest", type=Path, default=default_manifest)
    parser.add_argument("--source", type=Path, default=default_source)
    args = parser.parse_args(argv)

    try:
        manifest = load_manifest(args.manifest)
        result = verify_source_tree(args.source, manifest)
    except ManifestError as exc:
        print(f"NapCat 源码校验失败：{exc}", file=sys.stderr)
        return 1

    print(
        "NapCat 源码校验通过："
        f"{result.file_count} files, sha256={result.tree_sha256}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
