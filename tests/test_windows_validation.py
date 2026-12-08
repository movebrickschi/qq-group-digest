"""Safety contracts for the Windows installed-release validation harness."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.run_windows_validation import (
    VALIDATION_ROOT,
    ValidationError,
    _find_uninstaller,
    _install_leftovers,
    _installed_layout,
    _safe_validation_root,
    _scan_canaries,
    _wait_emptied,
)


def test_validation_root_is_confined_to_unique_build_subdirectory(tmp_path: Path) -> None:
    accepted = _safe_validation_root(VALIDATION_ROOT / "test-run")
    assert accepted.parent == VALIDATION_ROOT.resolve()
    with pytest.raises(ValidationError, match="唯一子目录"):
        _safe_validation_root(VALIDATION_ROOT)
    with pytest.raises(ValidationError, match="唯一子目录"):
        _safe_validation_root(tmp_path / "outside")


def test_secret_canary_scan_detects_persistence_without_echoing_values(
    tmp_path: Path,
) -> None:
    (tmp_path / "safe.log").write_text("token=[REDACTED]", encoding="utf-8")
    assert _scan_canaries(tmp_path, ["credential-canary"]) == {
        "files_scanned": 1,
        "matches": [],
    }
    (tmp_path / "unsafe.log").write_text("credential-canary", encoding="utf-8")
    with pytest.raises(ValidationError, match="canary 被持久化") as error:
        _scan_canaries(tmp_path, ["credential-canary"])
    assert "credential-canary" not in str(error.value)


def test_installed_layout_and_uninstaller_require_exact_local_artifacts(
    tmp_path: Path,
) -> None:
    required = [
        "QQ Group Digest.exe",
        "resources/app.asar",
        "resources/sidecar/qq-digest.exe",
        "resources/napcat/NapCatWinBootMain.exe",
        "resources/napcat/NapCatWinBootHook.dll",
        "resources/napcat/napcat.mjs",
        "resources/napcat/node_modules/express/package.json",
        "resources/release-metadata/python-runtime.cdx.json",
        "resources/THIRD_PARTY_NOTICES.md",
        "resources/licenses/QQ-Group-Digest-LICENSE.txt",
    ]
    for relative in required:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"artifact")
    executable, resources, sidecar = _installed_layout(tmp_path)
    assert executable.name == "QQ Group Digest.exe"
    assert resources == tmp_path / "resources"
    assert sidecar.name == "qq-digest.exe"

    uninstaller = tmp_path / "Uninstall QQ Group Digest.exe"
    uninstaller.write_bytes(b"MZ")
    assert _find_uninstaller(tmp_path) == uninstaller

    (tmp_path / "resources" / "app.asar").unlink()
    with pytest.raises(ValidationError, match="布局不完整"):
        _installed_layout(tmp_path)


def test_uninstall_cleanup_reports_leftovers_but_tolerates_an_empty_directory(
    tmp_path: Path,
) -> None:
    install_root = tmp_path / "install"
    nested = install_root / "resources" / "sidecar"
    nested.mkdir(parents=True)
    (nested / "qq-digest.exe").write_bytes(b"MZ")
    assert _install_leftovers(install_root) == [
        "resources",
        "resources/sidecar",
        "resources/sidecar/qq-digest.exe",
    ]
    assert _wait_emptied(install_root, timeout=0.2) is False

    (nested / "qq-digest.exe").unlink()
    nested.rmdir()
    (install_root / "resources").rmdir()
    assert _install_leftovers(install_root) == []
    assert install_root.is_dir()
    assert _wait_emptied(install_root, timeout=0.2) is True

    install_root.rmdir()
    assert _install_leftovers(install_root) == []
    assert _wait_emptied(install_root, timeout=0.2) is True
