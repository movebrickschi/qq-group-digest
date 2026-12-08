"""Generate deterministic CycloneDX metadata and truthful release checksums."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

_CYCLONEDX_NAMESPACE = uuid.UUID("e7b86189-c147-56a8-a814-9d6f98f401c3")


FIRST_PARTY_LICENSE = "MIT"


class MetadataError(RuntimeError):
    """Release metadata could not be generated without ambiguity."""


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _atomic_json(path: Path, value: Mapping[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def sha256_file(path: Path) -> str:
    path = Path(path)
    if not path.is_file() or _is_link_or_junction(path):
        raise MetadataError(f"待哈希制品必须是普通文件：{path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _requirements(path: Path) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for line_number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "==" not in line or any(token in line for token in (">=", "~=", "*", ";")):
            raise MetadataError(f"SBOM 输入依赖未精确固定（第 {line_number} 行）")
        name, version = (part.strip() for part in line.split("==", 1))
        if not name or not version:
            raise MetadataError(f"SBOM 输入依赖格式错误（第 {line_number} 行）")
        result.append((name, version))
    if not result:
        raise MetadataError("SBOM 输入依赖为空")
    return sorted(result, key=lambda item: (item[0].lower(), item[1]))


def _pypi_component(name: str, version: str) -> dict[str, Any]:
    normalized = name.lower().replace("_", "-")
    return {
        "type": "library",
        "bom-ref": f"pkg:pypi/{quote(normalized, safe='.-')}@{quote(version, safe='.-')}",
        "name": name,
        "version": version,
        "purl": f"pkg:pypi/{quote(normalized, safe='.-')}@{quote(version, safe='.-')}",
    }


def build_cyclonedx_sbom(
    *,
    requirements_path: Path,
    output_path: Path,
    app_version: str,
    electron_version: str,
    napcat_manifest: Mapping[str, Any],
) -> Path:
    """Build a deterministic CycloneDX 1.6 inventory of shipped runtimes."""
    upstream = napcat_manifest.get("upstream")
    source = napcat_manifest.get("source")
    license_data = napcat_manifest.get("license")
    if not all(isinstance(item, Mapping) for item in (upstream, source, license_data)):
        raise MetadataError("NapCat 清单缺少供应链字段")
    tag = upstream.get("tag")
    commit = upstream.get("commit")
    tree_hash = source.get("tree_sha256")
    license_id = license_data.get("spdx")
    if not all(isinstance(item, str) and item for item in (tag, commit, tree_hash, license_id)):
        raise MetadataError("NapCat 清单供应链字段无效")
    napcat_version = tag.removeprefix("v")

    components = [_pypi_component(name, version) for name, version in _requirements(requirements_path)]
    components.extend(
        [
            {
                "type": "framework",
                "bom-ref": f"pkg:npm/electron@{electron_version}",
                "name": "Electron",
                "version": electron_version,
                "purl": f"pkg:npm/electron@{electron_version}",
            },
            {
                "type": "application",
                "bom-ref": f"pkg:github/NapNeko/NapCatQQ@{napcat_version}",
                "name": str(napcat_manifest.get("name", "NapCatQQ")),
                "version": napcat_version,
                "purl": f"pkg:github/NapNeko/NapCatQQ@{napcat_version}",
                "licenses": [{"license": {"id": license_id}}],
                "properties": [
                    {"name": "qqdigest:source:commit", "value": commit},
                    {"name": "qqdigest:source:tree-sha256", "value": tree_hash},
                    {"name": "qqdigest:source:modified", "value": "false"},
                ],
            },
        ]
    )
    components.sort(key=lambda item: (item["name"].lower(), item["version"]))
    fingerprint = "\n".join(item["bom-ref"] for item in components)
    serial = uuid.uuid5(_CYCLONEDX_NAMESPACE, fingerprint)
    document = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "bom-ref": f"pkg:generic/qq-group-digest@{app_version}",
                "name": "QQ Group Digest",
                "version": app_version,
            },
            "properties": [
                {"name": "qqdigest:distribution:signed", "value": "false"},
                {"name": "qqdigest:first-party-license-file", "value": "absent"},
            ],
        },
        "components": components,
    }
    return _atomic_json(Path(output_path), document)


def write_release_manifest(
    *,
    output_dir: Path,
    artifacts: Mapping[str, Path],
    toolchain: Mapping[str, str],
    napcat: Mapping[str, str],
    validation: Mapping[str, str],
    signed: bool,
    signature_status: str,
) -> Path:
    """Write measured signature status and deterministic artifact hashes."""
    if not isinstance(signed, bool):
        raise MetadataError("发布签名状态必须是布尔值")
    if not isinstance(signature_status, str) or not signature_status:
        raise MetadataError("发布签名说明不能为空")
    if signed == signature_status.startswith("unsigned-"):
        raise MetadataError("发布签名布尔值与说明不一致")
    if not artifacts:
        raise MetadataError("发布清单至少需要一个制品")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    artifact_entries: dict[str, dict[str, Any]] = {}
    sums: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for label, raw_path in sorted(artifacts.items()):
        if not isinstance(label, str) or not label:
            raise MetadataError("发布制品标签无效")
        path = Path(raw_path)
        if path.name in seen_names:
            raise MetadataError("发布制品文件名必须唯一")
        seen_names.add(path.name)
        digest = sha256_file(path)
        artifact_entries[label] = {
            "filename": path.name,
            "sha256": digest,
            "size": path.stat().st_size,
        }
        sums.append((path.name, digest))

    manifest = {
        "schema_version": 1,
        "product": "QQ Group Digest",
        "platform": "windows",
        "arch": "x64",
        "signed": signed,
        "signature_status": signature_status,
        "first_party_license_status": FIRST_PARTY_LICENSE,
        "toolchain": dict(sorted(toolchain.items())),
        "napcat": dict(sorted(napcat.items())),
        "validation": dict(sorted(validation.items())),
        "artifacts": artifact_entries,
    }
    manifest_path = _atomic_json(output_dir / "release-manifest.json", manifest)
    sums_text = "".join(f"{digest}  {name}\n" for name, digest in sorted(sums))
    sums_path = output_dir / "SHA256SUMS.txt"
    temporary = sums_path.with_name(f".{sums_path.name}.tmp")
    temporary.write_text(sums_text, encoding="utf-8", newline="\n")
    os.replace(temporary, sums_path)
    return manifest_path


def verify_release_manifest(manifest_path: Path) -> dict[str, Any]:
    """Recompute every published artifact and require an exact checksum index."""
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file() or _is_link_or_junction(manifest_path):
        raise MetadataError(f"发布清单必须是普通文件：{manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MetadataError("发布清单不是有效 JSON") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise MetadataError("发布清单版本无效")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise MetadataError("发布清单缺少制品")

    expected_sums: dict[str, str] = {}
    for label, entry in artifacts.items():
        if not isinstance(label, str) or not label or not isinstance(entry, dict):
            raise MetadataError("发布清单制品条目无效")
        if set(entry) != {"filename", "sha256", "size"}:
            raise MetadataError(f"发布清单制品字段无效：{label}")
        filename = entry.get("filename")
        expected_hash = entry.get("sha256")
        expected_size = entry.get("size")
        if (
            not isinstance(filename, str)
            or not filename
            or Path(filename).name != filename
            or "/" in filename
            or "\\" in filename
            or not isinstance(expected_hash, str)
            or len(expected_hash) != 64
            or any(character not in "0123456789abcdef" for character in expected_hash)
            or not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
        ):
            raise MetadataError(f"发布清单制品值无效：{label}")
        if filename in expected_sums:
            raise MetadataError("发布清单制品文件名必须唯一")
        artifact = manifest_path.parent / filename
        actual_hash = sha256_file(artifact)
        if artifact.stat().st_size != expected_size or actual_hash != expected_hash:
            raise MetadataError(f"发布制品哈希或大小不匹配：{filename}")
        expected_sums[filename] = expected_hash

    sums_path = manifest_path.parent / "SHA256SUMS.txt"
    if not sums_path.is_file() or _is_link_or_junction(sums_path):
        raise MetadataError("发布目录缺少 SHA256SUMS.txt")
    actual_sums: dict[str, str] = {}
    for line_number, line in enumerate(
        sums_path.read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line:
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise MetadataError(f"SHA256SUMS 格式无效（第 {line_number} 行）")
        digest, filename = parts
        if (
            len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            or not filename
            or Path(filename).name != filename
            or "/" in filename
            or "\\" in filename
            or filename in actual_sums
        ):
            raise MetadataError(f"SHA256SUMS 条目无效（第 {line_number} 行）")
        actual_sums[filename] = digest
    if actual_sums != expected_sums:
        raise MetadataError("SHA256SUMS 与发布清单不一致")
    return manifest


def sha256_tree(root: Path) -> tuple[int, str]:
    """Hash a release tree by normalized paths while rejecting all reparse links."""
    root = Path(root)
    if not root.is_dir() or _is_link_or_junction(root):
        raise MetadataError(f"待哈希目录必须是普通目录：{root}")

    files: list[Path] = []
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise MetadataError(f"无法遍历待哈希目录：{current}") from exc
        for entry in entries:
            item = Path(entry.path)
            if _is_link_or_junction(item):
                raise MetadataError(
                    f"待哈希目录不能包含符号链接或联接：{item.relative_to(root)}"
                )
            if entry.is_dir(follow_symlinks=False):
                pending.append(item)
            elif entry.is_file(follow_symlinks=False):
                files.append(item)
            else:
                raise MetadataError(
                    f"待哈希目录包含非普通文件：{item.relative_to(root)}"
                )

    digest = hashlib.sha256()
    for item in sorted(files, key=lambda value: value.relative_to(root).as_posix()):
        relative = item.relative_to(root).as_posix().encode("utf-8")
        digest.update(relative)
        digest.update(b"\0")
        with item.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    if not files:
        raise MetadataError("待哈希目录为空")
    return len(files), digest.hexdigest()


def collect_python_licenses(
    *,
    requirements_path: Path,
    output_path: Path,
    include_build_artifacts: tuple[str, ...] = ("PyInstaller",),
) -> Path:
    """Copy installed license texts and emit a machine-readable package inventory."""
    import importlib.metadata
    import re
    import shutil

    output_path = Path(output_path)
    license_root = output_path.parent / "licenses" / "python"
    license_root.mkdir(parents=True, exist_ok=True)
    requested = _requirements(requirements_path)
    for package in include_build_artifacts:
        try:
            requested.append((package, importlib.metadata.version(package)))
        except importlib.metadata.PackageNotFoundError as exc:
            raise MetadataError(f"无法收集构建产物许可：{package}") from exc

    records: list[dict[str, Any]] = []
    for name, expected_version in sorted(requested, key=lambda item: item[0].lower()):
        try:
            distribution = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise MetadataError(f"无法收集 Python 依赖许可：{name}") from exc
        actual_version = distribution.version
        if actual_version != expected_version:
            raise MetadataError(
                f"Python 依赖许可版本不匹配：{name} 应为 {expected_version}，当前 {actual_version}"
            )
        metadata = distribution.metadata
        classifiers = [
            value.removeprefix("License :: ")
            for value in metadata.get_all("Classifier", [])
            if value.startswith("License :: ")
        ]
        declared = metadata.get("License-Expression") or metadata.get("License") or "UNKNOWN"
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        target_root = license_root / f"{safe_name}-{actual_version}"
        copied: list[str] = []
        for entry in distribution.files or ():
            filename = Path(str(entry)).name.lower()
            if not any(token in filename for token in ("license", "licence", "copying", "notice")):
                continue
            source = Path(distribution.locate_file(entry))
            if not source.is_file() or source.is_symlink() or source.stat().st_size > 2 * 1024 * 1024:
                continue
            target_root.mkdir(parents=True, exist_ok=True)
            target = target_root / Path(str(entry)).name
            if target.exists():
                target = target_root / f"{len(copied):03d}-{target.name}"
            shutil.copy2(source, target)
            copied.append(target.relative_to(output_path.parent).as_posix())
        records.append(
            {
                "name": name,
                "version": actual_version,
                "declared_license": declared.strip() if isinstance(declared, str) else "UNKNOWN",
                "license_classifiers": sorted(classifiers),
                "license_files": sorted(copied),
                "project_url": metadata.get("Project-URL") or metadata.get("Home-page"),
                "shipped_artifact": name.lower() == "pyinstaller",
            }
        )
    return _atomic_json(output_path, {"schema_version": 1, "packages": records})
