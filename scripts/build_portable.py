"""Pack the built win-unpacked tree into the no-installer zip and index it.

The portable archive ships the same binaries as the NSIS installer, so it is
built from ``win-unpacked`` rather than from a second Electron run. Entries are
written with a fixed timestamp and POSIX separators: .NET's
``ZipFile.CreateFromDirectory`` emits backslash, code-page entry names that many
extractors mangle, and filesystem mtimes would make two identical builds hash
differently.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_sidecar import validate_sidecar_layout  # noqa: E402
from scripts.release_metadata import (  # noqa: E402
    sha256_file,
    verify_release_manifest,
    write_release_manifest,
)

DESKTOP = ROOT / "desktop"
RELEASE = DESKTOP / "release"
UNPACKED = RELEASE / "win-unpacked"
STAGING = RELEASE / "portable" / "QQ-Group-Digest-0.1.0-portable"
ZIP_PATH = RELEASE / "QQ-Group-Digest-Portable-0.1.0-x64.zip"
README_SOURCE = ROOT / "packaging" / "windows" / "portable-readme.txt"
README_NAME = "使用说明.txt"
APPLICATION = "QQ Group Digest.exe"
MANIFEST_LABEL = "portable_zip"
# MS-DOS epoch: the earliest timestamp the zip format can store.
FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


class PortableError(RuntimeError):
    """The portable archive failed a layout or round-trip gate."""


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def stage_portable_tree(
    *,
    unpacked: Path = UNPACKED,
    staging: Path = STAGING,
    readme_source: Path = README_SOURCE,
) -> Path:
    """Mirror win-unpacked into the staging root and add the reader-facing notes."""
    unpacked = Path(unpacked)
    if not unpacked.is_dir() or _is_link(unpacked):
        raise PortableError(f"win-unpacked 无效：{unpacked}")
    if not (unpacked / APPLICATION).is_file():
        raise PortableError(f"win-unpacked 缺少 {APPLICATION}")
    validate_sidecar_layout(unpacked / "resources" / "sidecar")

    staging = Path(staging)
    if staging.exists():
        if _is_link(staging) or not staging.is_dir():
            raise PortableError("免安装暂存路径必须是普通目录")
        shutil.rmtree(staging)
    staging.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(unpacked, staging, symlinks=False)

    # A BOM keeps Windows 记事本 from guessing GBK and rendering the notes as 乱码.
    text = Path(readme_source).read_text(encoding="utf-8")
    (staging / README_NAME).write_text(text, encoding="utf-8-sig", newline="\r\n")
    return staging


def pack_portable_zip(*, staging: Path = STAGING, zip_path: Path = ZIP_PATH) -> Path:
    """Write every staged file under a single top-level directory, deterministically."""
    staging = Path(staging)
    files = sorted(path for path in staging.rglob("*") if path.is_file())
    if not files:
        raise PortableError(f"免安装暂存目录为空：{staging}")

    zip_path = Path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = zip_path.with_name(f".{zip_path.name}.tmp")
    temporary.unlink(missing_ok=True)
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in files:
            arcname = f"{staging.name}/{path.relative_to(staging).as_posix()}"
            info = zipfile.ZipInfo(arcname, date_time=FIXED_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 0
            info.external_attr = 0o644 << 16
            with path.open("rb") as handle, archive.open(info, "w") as target:
                shutil.copyfileobj(handle, target, 1024 * 1024)
    os.replace(temporary, zip_path)
    return zip_path


def verify_portable_zip(*, staging: Path = STAGING, zip_path: Path = ZIP_PATH) -> int:
    """Extract the archive and require the payload to survive the round trip."""
    staging = Path(staging)
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        if any("\\" in name for name in names):
            raise PortableError("免安装 zip 含反斜杠条目名")
        roots = {name.split("/", 1)[0] for name in names}
        if roots != {staging.name}:
            raise PortableError(f"免安装 zip 顶层目录必须唯一：{sorted(roots)}")
        if f"{staging.name}/{README_NAME}" not in names:
            raise PortableError(f"免安装 zip 缺少 {README_NAME}")

    extracted = Path(tempfile.mkdtemp(prefix="qqd-portable-check-"))
    try:
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(extracted)
        root = extracted / staging.name
        expected = sha256_file(staging / APPLICATION)
        if sha256_file(root / APPLICATION) != expected:
            raise PortableError("免安装 zip 解压后的主程序哈希不匹配")
        staged_count = sum(1 for path in staging.rglob("*") if path.is_file())
        extracted_count = sum(1 for path in root.rglob("*") if path.is_file())
        if staged_count != extracted_count:
            raise PortableError(
                f"免安装 zip 文件数不匹配：暂存 {staged_count}，解压 {extracted_count}"
            )
        return staged_count
    finally:
        shutil.rmtree(extracted, ignore_errors=True)


def index_portable_zip(*, release: Path = RELEASE, zip_path: Path = ZIP_PATH) -> Path:
    """Republish the manifest and SHA256SUMS so the zip is a first-class artifact."""
    release = Path(release)
    manifest_path = release / "release-manifest.json"
    manifest: Mapping[str, Any] = verify_release_manifest(manifest_path)
    artifacts: dict[str, Path] = {
        str(label): release / str(entry["filename"])
        for label, entry in manifest["artifacts"].items()
        if label != MANIFEST_LABEL
    }
    artifacts[MANIFEST_LABEL] = Path(zip_path)
    published = write_release_manifest(
        output_dir=release,
        artifacts=artifacts,
        toolchain={str(k): str(v) for k, v in manifest["toolchain"].items()},
        napcat={str(k): str(v) for k, v in manifest["napcat"].items()},
        validation={str(k): str(v) for k, v in manifest["validation"].items()},
        signed=bool(manifest["signed"]),
        signature_status=str(manifest["signature_status"]),
    )
    verify_release_manifest(published)
    return published


def build_portable(*, index: bool = True) -> Path:
    staging = stage_portable_tree()
    zip_path = pack_portable_zip(staging=staging)
    count = verify_portable_zip(staging=staging, zip_path=zip_path)
    if index:
        index_portable_zip(zip_path=zip_path)
    print(f"免安装包构建完成：{zip_path}")
    print(f"  文件数：{count}")
    print(f"  大小：{zip_path.stat().st_size:,} 字节")
    print(f"  sha256：{sha256_file(zip_path)}")
    return zip_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 QQ Digest 免安装 zip")
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="只打包，不更新 release-manifest.json 与 SHA256SUMS.txt",
    )
    args = parser.parse_args(argv)
    try:
        build_portable(index=not args.no_index)
    except (OSError, PortableError, RuntimeError) as exc:
        print(f"免安装包构建失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
