"""Windows sidecar、SBOM 与发布元数据契约测试。"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from scripts.build_portable import (
    PortableError,
    index_portable_zip,
    pack_portable_zip,
    stage_portable_tree,
    verify_portable_zip,
)
from scripts.build_release import (
    ReleaseError,
    _unsigned_build_environment,
    _verify_unsigned_authenticode,
)
from scripts.build_sidecar import PackagingError, load_release_lock, validate_sidecar_layout
from scripts.release_metadata import (
    MetadataError,
    build_cyclonedx_sbom,
    verify_release_manifest,
    write_release_manifest,
)

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging" / "windows"


def _pinned_lines(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_release_toolchain_and_requirements_are_exactly_pinned() -> None:
    lock = load_release_lock(PACKAGING / "release-toolchain.json")
    assert lock == {
        "schema_version": 1,
        "python": "3.12.6",
        "pyinstaller": "6.21.0",
        "cyclonedx_bom": "7.3.1",
        "node": "20.19.5",
        "pnpm": "9.15.9",
        "electron": "35.7.5",
        "electron_builder": "26.0.12",
        "platform": "windows",
        "arch": "x64",
        "target": "nsis",
    }
    for name in ("requirements-runtime.lock", "requirements-build.lock"):
        lines = _pinned_lines(PACKAGING / name)
        assert lines
        assert all("==" in line and not any(token in line for token in (">=", "~=", "*")) for line in lines)


def test_pyinstaller_spec_is_onedir_and_collects_runtime_assets() -> None:
    spec = (PACKAGING / "qq-digest.spec").read_text(encoding="utf-8")
    assert "COLLECT(" in spec
    assert "qq-digest" in spec
    assert "qq_digest/static" in spec.replace("\\\\", "/")
    assert "qq_digest.desktop.runtime" in spec
    assert "qq_digest.desktop.setup" in spec
    assert "onefile" not in spec.lower()


def test_sidecar_layout_requires_exe_static_assets_and_no_links(tmp_path: Path) -> None:
    sidecar = tmp_path / "qq-digest"
    static = sidecar / "_internal" / "qq_digest" / "static" / "web"
    static.mkdir(parents=True)
    (sidecar / "qq-digest.exe").write_bytes(b"MZ")
    for name in ("index.html", "app.css", "app.js"):
        (static / name).write_text(name, encoding="utf-8")
    validate_sidecar_layout(sidecar)

    (static / "app.js").unlink()
    with pytest.raises(PackagingError, match="静态资源"):
        validate_sidecar_layout(sidecar)


def _fake_unpacked(root: Path) -> Path:
    unpacked = root / "win-unpacked"
    static = unpacked / "resources" / "sidecar" / "_internal" / "qq_digest" / "static" / "web"
    static.mkdir(parents=True)
    (unpacked / "resources" / "sidecar" / "qq-digest.exe").write_bytes(b"MZsidecar")
    for name in ("index.html", "app.css", "app.js"):
        (static / name).write_text(name, encoding="utf-8")
    (unpacked / "QQ Group Digest.exe").write_bytes(b"MZapp")
    (unpacked / "locales").mkdir()
    (unpacked / "locales" / "zh-CN.pak").write_bytes(b"pak")
    return unpacked


def test_portable_zip_is_single_rooted_posix_named_and_reproducible(tmp_path: Path) -> None:
    unpacked = _fake_unpacked(tmp_path)
    readme_source = tmp_path / "portable-readme.txt"
    readme_source.write_text("免安装说明\n", encoding="utf-8")
    staging = tmp_path / "portable" / "QQ-Group-Digest-0.1.0-portable"
    zip_path = tmp_path / "portable.zip"

    stage_portable_tree(unpacked=unpacked, staging=staging, readme_source=readme_source)
    pack_portable_zip(staging=staging, zip_path=zip_path)
    first = zip_path.read_bytes()
    assert verify_portable_zip(staging=staging, zip_path=zip_path) == 7

    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
    assert all("\\" not in name for name in names)
    assert {name.split("/", 1)[0] for name in names} == {staging.name}
    assert f"{staging.name}/使用说明.txt" in names
    # Windows 记事本 guesses GBK without a BOM and renders the notes as 乱码.
    assert (staging / "使用说明.txt").read_bytes().startswith(b"\xef\xbb\xbf")

    # Two packs of one build must hash the same, or the published checksum only
    # describes the moment the archive happened to be written.
    pack_portable_zip(staging=staging, zip_path=zip_path)
    assert zip_path.read_bytes() == first


def test_portable_zip_verification_rejects_a_truncated_archive(tmp_path: Path) -> None:
    unpacked = _fake_unpacked(tmp_path)
    readme_source = tmp_path / "portable-readme.txt"
    readme_source.write_text("免安装说明\n", encoding="utf-8")
    staging = tmp_path / "portable" / "QQ-Group-Digest-0.1.0-portable"
    zip_path = tmp_path / "portable.zip"
    stage_portable_tree(unpacked=unpacked, staging=staging, readme_source=readme_source)
    pack_portable_zip(staging=staging, zip_path=zip_path)

    with zipfile.ZipFile(zip_path) as source:
        keep = [name for name in source.namelist() if not name.endswith("zh-CN.pak")]
        payload = {name: source.read(name) for name in keep}
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in payload.items():
            target.writestr(name, data)

    with pytest.raises(PortableError, match="文件数不匹配"):
        verify_portable_zip(staging=staging, zip_path=zip_path)


def test_portable_zip_joins_the_manifest_without_dropping_other_artifacts(
    tmp_path: Path,
) -> None:
    installer = tmp_path / "QQ-Group-Digest-Setup-0.1.0-x64.exe"
    installer.write_bytes(b"installer")
    report = tmp_path / "windows-validation-report.json"
    report.write_bytes(b"{}")
    zip_path = tmp_path / "QQ-Group-Digest-Portable-0.1.0-x64.zip"
    zip_path.write_bytes(b"portable")
    write_release_manifest(
        output_dir=tmp_path,
        artifacts={"installer": installer, "windows_validation_report": report},
        toolchain={"node": "20.19.5"},
        napcat={"commit": "abc123"},
        validation={"windows_10_x64": "not-run-no-machine"},
        signed=False,
        signature_status="unsigned-no-certificate",
    )

    published = index_portable_zip(release=tmp_path, zip_path=zip_path)

    manifest = json.loads(published.read_text(encoding="utf-8"))
    assert set(manifest["artifacts"]) == {
        "installer",
        "windows_validation_report",
        "portable_zip",
    }
    assert manifest["artifacts"]["portable_zip"] == {
        "filename": zip_path.name,
        "sha256": hashlib.sha256(b"portable").hexdigest(),
        "size": 8,
    }
    assert manifest["validation"]["windows_10_x64"] == "not-run-no-machine"
    sums = (tmp_path / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert zip_path.name in sums

    # Re-indexing must stay idempotent rather than accumulate a second entry.
    index_portable_zip(release=tmp_path, zip_path=zip_path)
    assert set(json.loads(published.read_text(encoding="utf-8"))["artifacts"]) == {
        "installer",
        "windows_validation_report",
        "portable_zip",
    }


def test_sbom_contains_python_electron_and_pinned_napcat(tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.lock"
    requirements.write_text("httpx==0.28.1\nwebsockets==15.0.1\n", encoding="utf-8")
    napcat = {
        "name": "NapCatQQ",
        "upstream": {"tag": "v4.18.13", "commit": "abc123"},
        "source": {"tree_sha256": "f" * 64},
        "license": {"spdx": "LicenseRef-NapCat-Limited-Redistribution"},
    }
    output = tmp_path / "runtime.cdx.json"

    build_cyclonedx_sbom(
        requirements_path=requirements,
        output_path=output,
        app_version="0.1.0",
        electron_version="35.7.5",
        napcat_manifest=napcat,
    )

    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["bomFormat"] == "CycloneDX"
    assert document["specVersion"] == "1.6"
    components = {(item["name"], item["version"]): item for item in document["components"]}
    assert ("httpx", "0.28.1") in components
    assert ("Electron", "35.7.5") in components
    assert ("NapCatQQ", "4.18.13") in components
    assert components[("NapCatQQ", "4.18.13")]["licenses"][0]["license"]["id"].startswith("LicenseRef-")


def test_release_manifest_is_unsigned_truthful_and_hashes_artifacts(tmp_path: Path) -> None:
    installer = tmp_path / "QQ-Group-Digest-Setup-0.1.0-x64.exe"
    installer.write_bytes(b"installer")
    output = tmp_path

    manifest_path = write_release_manifest(
        output_dir=output,
        artifacts={"installer": installer},
        toolchain={"node": "20.19.5", "python": "3.12.6"},
        napcat={"commit": "abc123", "tree_sha256": "f" * 64},
        validation={
            "windows_11_x64": "automated-smoke-only",
            "windows_10_x64": "not-run-no-machine",
            "qr_login": "not-run-no-interactive-account",
        },
        signed=False,
        signature_status="unsigned-no-certificate",
    )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["signed"] is False
    assert manifest["signature_status"] == "unsigned-no-certificate"
    assert manifest["validation"]["windows_10_x64"] == "not-run-no-machine"
    expected = hashlib.sha256(b"installer").hexdigest()
    assert manifest["artifacts"]["installer"]["sha256"] == expected
    sums = (output / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert f"{expected}  {installer.name}" in sums


def test_release_manifest_verifier_detects_artifact_and_checksum_tampering(
    tmp_path: Path,
) -> None:
    installer = tmp_path / "installer.exe"
    installer.write_bytes(b"original")
    manifest_path = write_release_manifest(
        output_dir=tmp_path,
        artifacts={"installer": installer},
        toolchain={"node": "20.19.5"},
        napcat={"commit": "abc123"},
        validation={"windows_10_x64": "not-run-no-machine"},
        signed=False,
        signature_status="unsigned-no-certificate",
    )
    assert verify_release_manifest(manifest_path)["artifacts"]["installer"]["size"] == 8

    installer.write_bytes(b"tampered")
    with pytest.raises(MetadataError, match="哈希或大小"):
        verify_release_manifest(manifest_path)

    installer.write_bytes(b"original")
    sums_path = tmp_path / "SHA256SUMS.txt"
    sums_path.write_text("0" * 64 + "  installer.exe\n", encoding="utf-8")
    with pytest.raises(MetadataError, match="SHA256SUMS"):
        verify_release_manifest(manifest_path)


def test_unsigned_release_rejects_signing_environment_and_measures_authenticode(
    tmp_path: Path,
) -> None:
    assert _unsigned_build_environment({"PATH": "test"})["CSC_IDENTITY_AUTO_DISCOVERY"] == "false"
    with pytest.raises(ReleaseError, match="CSC_LINK"):
        _unsigned_build_environment({"CSC_LINK": "certificate"})
    with pytest.raises(ReleaseError, match="CSC_IDENTITY_AUTO_DISCOVERY"):
        _unsigned_build_environment({"CSC_IDENTITY_AUTO_DISCOVERY": "true"})

    application = tmp_path / "application.exe"
    installer = tmp_path / "installer.exe"
    application.write_bytes(b"MZ")
    installer.write_bytes(b"MZ")

    def unsigned_runner(argv: list[str], **_kwargs: object) -> object:
        import subprocess

        payload = {"status": "NotSigned", "signer_thumbprint": None}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    assert _verify_unsigned_authenticode(
        {"application": application, "installer": installer},
        run=unsigned_runner,
    ) == "unsigned-no-certificate"

    def signed_runner(argv: list[str], **_kwargs: object) -> object:
        import subprocess

        payload = {"status": "Valid", "signer_thumbprint": "ABC123"}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    with pytest.raises(ReleaseError, match="非预期 Authenticode"):
        _verify_unsigned_authenticode({"installer": installer}, run=signed_runner)


def test_three_artifact_manifest_rejects_each_sbom_path_and_checksum_tamper(
    tmp_path: Path,
) -> None:
    artifacts = {
        "installer": tmp_path / "installer.exe",
        "python_sbom": tmp_path / "python-runtime.cdx.json",
        "runtime_sbom": tmp_path / "runtime-components.cdx.json",
    }
    original = {
        "installer": b"installer",
        "python_sbom": b'{"bomFormat":"CycloneDX","kind":"python"}',
        "runtime_sbom": b'{"bomFormat":"CycloneDX","kind":"runtime"}',
    }
    for label, path in artifacts.items():
        path.write_bytes(original[label])
    manifest_path = write_release_manifest(
        output_dir=tmp_path,
        artifacts=artifacts,
        toolchain={"node": "20.19.5"},
        napcat={"commit": "abc123"},
        validation={"windows_10_x64": "not-run-no-machine"},
        signed=False,
        signature_status="unsigned-no-certificate",
    )
    verify_release_manifest(manifest_path)

    for label, path in artifacts.items():
        path.write_bytes(original[label] + b"tamper")
        with pytest.raises(MetadataError, match="哈希或大小"):
            verify_release_manifest(manifest_path)
        path.write_bytes(original[label])

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"]["python_sbom"]["filename"] = "../outside.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(MetadataError, match="制品值"):
        verify_release_manifest(manifest_path)

    manifest_path = write_release_manifest(
        output_dir=tmp_path,
        artifacts=artifacts,
        toolchain={"node": "20.19.5"},
        napcat={"commit": "abc123"},
        validation={"windows_10_x64": "not-run-no-machine"},
        signed=False,
        signature_status="unsigned-no-certificate",
    )
    sums = tmp_path / "SHA256SUMS.txt"
    sums.write_text(
        sums.read_text(encoding="utf-8") + "0" * 64 + "  unexpected.bin\n",
        encoding="utf-8",
    )
    with pytest.raises(MetadataError, match="SHA256SUMS"):
        verify_release_manifest(manifest_path)
