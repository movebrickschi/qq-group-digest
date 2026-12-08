"""NapCat shell and installed QQ build compatibility pre-check."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from qq_digest.desktop.napcat import (
    NapCatTargetQQ,
    napcat_qq_version_hint,
    read_napcat_target_qq,
)


def _release_root(tmp_path: Path, payload: Any) -> Path:
    root = tmp_path / "napcat-shell"
    root.mkdir()
    (root / "qqnt.json").write_text(
        payload if isinstance(payload, str) else json.dumps(payload),
        encoding="utf-8",
    )
    return root


def test_target_manifest_reports_version_and_build(tmp_path: Path) -> None:
    root = _release_root(tmp_path, {"version": "9.9.22-40990", "buildVersion": 40990})

    assert read_napcat_target_qq(root) == NapCatTargetQQ("9.9.22-40990", "40990")


def test_unreadable_target_manifest_is_unknown(tmp_path: Path) -> None:
    assert read_napcat_target_qq(tmp_path / "missing") == NapCatTargetQQ(None, None)
    assert read_napcat_target_qq(_release_root(tmp_path, "not json")) == NapCatTargetQQ(
        None, None
    )


def test_matching_qq_build_needs_no_hint(tmp_path: Path) -> None:
    root = _release_root(tmp_path, {"version": "9.9.22-40990", "buildVersion": "40990"})

    hint = napcat_qq_version_hint(
        root,
        tmp_path / "QQ.exe",
        qq_version_reader=lambda _path: "9.9.22.40990",
    )

    assert hint is None


def test_mismatched_qq_build_names_both_versions(tmp_path: Path) -> None:
    root = _release_root(tmp_path, {"version": "9.9.22-40990", "buildVersion": "40990"})

    hint = napcat_qq_version_hint(
        root,
        tmp_path / "QQ.exe",
        qq_version_reader=lambda _path: "9.9.31.49738",
    )

    assert hint is not None
    assert "9.9.22-40990" in hint
    assert "9.9.31.49738" in hint
    # The hint is appended to a bounded protocol error, so it must stay short.
    assert len(hint) <= 120
    # Upstream boots mismatched pairs, so this must read as a possible cause.
    assert "可能" in hint


def test_unknown_versions_produce_no_hint(tmp_path: Path) -> None:
    root = _release_root(tmp_path, {"version": "9.9.22-40990", "buildVersion": "40990"})
    empty = tmp_path / "empty"
    empty.mkdir()

    assert (
        napcat_qq_version_hint(
            root, tmp_path / "QQ.exe", qq_version_reader=lambda _path: None
        )
        is None
    )
    assert (
        napcat_qq_version_hint(
            empty, tmp_path / "QQ.exe", qq_version_reader=lambda _path: "9.9.31.49738"
        )
        is None
    )
