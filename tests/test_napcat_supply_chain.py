"""NapCat 上游源码固定与离线完整性校验。"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

from scripts.verify_napcat_source import (
    ManifestError,
    calculate_tree_digest,
    load_manifest,
    verify_source_tree,
)

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "third_party" / "napcat.lock.json"
SOURCE_PATH = ROOT / "third_party" / "napcat"

PINNED_REPOSITORY = "https://github.com/NapNeko/NapCatQQ.git"
PINNED_TAG = "v4.18.13"
PINNED_COMMIT = "63f06d4dd2bd25ba1d3cd056e183bfb2689a4f92"


def test_manifest_pins_the_authorized_upstream_release() -> None:
    """清单必须固定来源、版本、提交、许可和已确认的授权范围。"""
    manifest = load_manifest(MANIFEST_PATH)

    assert manifest["schema_version"] == 1
    assert manifest["upstream"]["repository"] == PINNED_REPOSITORY
    assert manifest["upstream"]["tag"] == PINNED_TAG
    assert manifest["upstream"]["commit"] == PINNED_COMMIT
    assert manifest["upstream"]["source_archive"].endswith(PINNED_COMMIT)
    assert len(manifest["upstream"]["archive_sha256"]) == 64
    assert manifest["build"]["node"] == "20.19.5"
    assert manifest["build"]["pnpm"] == "9.15.9"
    assert manifest["build"]["commands"] == [
        "pnpm install --frozen-lockfile",
        "pnpm --filter napcat-webui-frontend run build",
        "pnpm run build:shell",
        "pnpm --filter napcat-plugin-builtin run build",
    ]
    assert manifest["license"]["spdx"] == "LicenseRef-NapCat-Limited-Redistribution"
    assert manifest["license"]["path"] == "LICENSE"
    assert manifest["authorization"]["status"] == "confirmed-by-project-owner"
    assert set(manifest["authorization"]["scope"]) == {
        "public-source-redistribution",
        "source-build-and-integration",
        "windows-installer-redistribution",
        "non-commercial-use",
    }
    assert manifest["source"]["file_count"] > 0
    assert len(manifest["source"]["tree_sha256"]) == 64


def test_tree_digest_is_deterministic_and_content_sensitive(tmp_path: Path) -> None:
    """摘要与创建顺序无关，但路径或内容的任何变化都会改变结果。"""
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    (first / "b.txt").write_bytes(b"second\n")
    (first / "a.txt").write_bytes(b"first\n")
    (second / "a.txt").write_bytes(b"first\n")
    (second / "b.txt").write_bytes(b"second\n")

    first_digest, first_count = calculate_tree_digest(first)
    second_digest, second_count = calculate_tree_digest(second)
    assert (first_digest, first_count) == (second_digest, second_count)

    (second / "b.txt").write_bytes(b"changed\n")
    changed_digest, changed_count = calculate_tree_digest(second)
    assert changed_count == second_count
    assert changed_digest != second_digest


def test_tree_digest_rejects_symbolic_links(tmp_path: Path) -> None:
    """校验器不跟随链接，避免摘要逃出固定源码目录。"""
    target = tmp_path / "target.txt"
    target.write_text("target", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("当前 Windows 环境不允许创建符号链接")

    with pytest.raises(ManifestError, match="符号链接"):
        calculate_tree_digest(tmp_path)


@pytest.mark.skipif(
    not SOURCE_PATH.is_dir(), reason="NapCat source can be installed using third_party/README.md"
)
def test_external_source_matches_the_lock_manifest() -> None:
    """本地取得的完整上游快照必须逐字节匹配锁定摘要。"""
    manifest = load_manifest(MANIFEST_PATH)
    result = verify_source_tree(SOURCE_PATH, manifest)

    assert result.file_count == manifest["source"]["file_count"]
    assert result.tree_sha256 == manifest["source"]["tree_sha256"]
    assert (SOURCE_PATH / manifest["license"]["path"]).is_file()
    assert not (SOURCE_PATH / ".git").exists()


def test_manifest_loader_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "napcat.lock.json"
    path.write_text("{not-json", encoding="utf-8")

    with pytest.raises(ManifestError, match="不是合法 JSON"):
        load_manifest(path)


def test_manifest_file_is_canonical_json() -> None:
    """清单格式保持稳定，避免无意义的供应链元数据差异。"""
    raw = MANIFEST_PATH.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    expected = json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert raw == expected


def test_third_party_notice_records_napcat_provenance_and_license() -> None:
    notice = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")

    assert "## NapCatQQ" in notice
    assert "Version: `v4.18.13`" in notice
    assert PINNED_COMMIT in notice
    assert "third_party/napcat/LICENSE" in notice
    assert "Limited Redistribution License" in notice
    assert "non-commercial" in notice.lower()
    assert "NapNeko/qq_dump_db" in notice


def test_repository_rules_preserve_the_raw_upstream_snapshot() -> None:
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    ignores = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()

    assert attributes.splitlines()[-1] == "third_party/napcat/** -text"
    assert "/data/" in ignores
    assert "/.env" in ignores
    assert "data/" not in ignores
    assert ".env" not in ignores
    assert "/build/" in ignores
    assert "/third_party/napcat/" in ignores


def test_missing_external_source_points_to_setup_instructions(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match=r"third_party/README\.md"):
        verify_source_tree(tmp_path / "napcat", load_manifest(MANIFEST_PATH))


def test_manifest_loader_rejects_supply_chain_field_tampering(tmp_path: Path) -> None:
    original = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    mutations = [
        (("source", "unmodified"), False),
        (("source", "path"), "third_party/other"),
        (("upstream", "repository"), "https://attacker.invalid/NapCatQQ.git"),
        (("upstream", "source_archive"), "https://attacker.invalid/source.tar.gz"),
        (("upstream", "archive_sha256"), "0" * 63),
        (("license", "path"), "../LICENSE"),
        (("license", "commercial_use"), True),
        (("authorization", "status"), "unconfirmed"),
        (("authorization", "evidence"), "missing"),
        (("build", "node"), "latest"),
    ]
    for index, (keys, value) in enumerate(mutations):
        document = copy.deepcopy(original)
        document[keys[0]][keys[1]] = value
        path = tmp_path / f"tampered-{index}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ManifestError):
            load_manifest(path)

    document = copy.deepcopy(original)
    document["unexpected"] = True
    path = tmp_path / "unknown-field.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ManifestError, match="未知字段"):
        load_manifest(path)


def test_source_verification_detects_added_deleted_renamed_and_modified_files(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "LICENSE").write_text("license", encoding="utf-8")
    original_file = source / "module.mjs"
    original_file.write_text("original", encoding="utf-8")
    digest, count = calculate_tree_digest(source)
    manifest = copy.deepcopy(load_manifest(MANIFEST_PATH))
    manifest["source"]["tree_sha256"] = digest
    manifest["source"]["file_count"] = count
    verify_source_tree(source, manifest)

    added = source / "added.txt"
    added.write_text("added", encoding="utf-8")
    with pytest.raises(ManifestError, match="文件数"):
        verify_source_tree(source, manifest)
    added.unlink()

    original_file.write_text("modified", encoding="utf-8")
    with pytest.raises(ManifestError, match="摘要"):
        verify_source_tree(source, manifest)
    original_file.write_text("original", encoding="utf-8")

    renamed = source / "renamed.mjs"
    original_file.rename(renamed)
    with pytest.raises(ManifestError, match="摘要"):
        verify_source_tree(source, manifest)
    renamed.rename(original_file)

    original_file.unlink()
    with pytest.raises(ManifestError, match="文件数"):
        verify_source_tree(source, manifest)


def test_source_verification_rejects_git_metadata_and_windows_junctions(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "LICENSE").write_text("license", encoding="utf-8")
    (source / ".git").mkdir()
    with pytest.raises(ManifestError, match="Git 元数据"):
        calculate_tree_digest(source)
    (source / ".git").rmdir()

    if os.name != "nt":
        pytest.skip("Windows junction test")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "payload.txt").write_text("outside", encoding="utf-8")
    junction = source / "junction"
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if completed.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建 junction")
    with pytest.raises(ManifestError, match="符号链接或联接"):
        calculate_tree_digest(source)
