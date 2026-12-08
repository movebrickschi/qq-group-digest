"""桌面 AppData 路径、旧数据迁移和配置写回注入。"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from qq_digest import config as config_module
from qq_digest.config import load_config
from qq_digest.desktop.paths import (
    DesktopPathError,
    DesktopPaths,
    migrate_legacy_layout,
)
from qq_digest.schedule import ScheduleConfig, to_api_payload
from qq_digest.web import start_web_server


def _layout(tmp_path: Path) -> DesktopPaths:
    return DesktopPaths.from_environment(
        {
            "APPDATA": str(tmp_path / "Roaming"),
            "LOCALAPPDATA": str(tmp_path / "Local"),
        }
    )


def test_desktop_layout_uses_roaming_for_config_and_local_for_runtime(
    tmp_path: Path,
) -> None:
    paths = _layout(tmp_path)

    assert paths.roaming_root == tmp_path / "Roaming" / "QQDigest"
    assert paths.local_root == tmp_path / "Local" / "QQDigest"
    assert paths.config_file == paths.roaming_root / "config.yaml"
    assert paths.data_dir == paths.local_root / "data"
    assert paths.logs_dir == paths.local_root / "logs"
    assert paths.runtime_dir == paths.local_root / "runtime"
    assert paths.napcat_dir == paths.local_root / "napcat"


def test_desktop_layout_requires_absolute_windows_appdata_roots(tmp_path: Path) -> None:
    with pytest.raises(DesktopPathError, match="APPDATA"):
        DesktopPaths.from_environment({"LOCALAPPDATA": str(tmp_path)})
    with pytest.raises(DesktopPathError, match="LOCALAPPDATA"):
        DesktopPaths.from_environment({"APPDATA": str(tmp_path)})
    with pytest.raises(DesktopPathError, match="绝对路径"):
        DesktopPaths.from_environment(
            {"APPDATA": "relative/roaming", "LOCALAPPDATA": str(tmp_path)}
        )


def test_ensure_directories_creates_only_the_required_directory_tree(
    tmp_path: Path,
) -> None:
    paths = _layout(tmp_path)
    paths.ensure_directories()

    for directory in (
        paths.roaming_root,
        paths.local_root,
        paths.data_dir,
        paths.logs_dir,
        paths.runtime_dir,
        paths.napcat_dir,
    ):
        assert directory.is_dir()
    assert not paths.config_file.exists()


def test_load_config_resolves_desktop_defaults_and_relative_paths_from_local_root(
    tmp_path: Path,
) -> None:
    paths = _layout(tmp_path)
    paths.ensure_directories()
    paths.config_file.write_text(
        yaml.safe_dump(
            {
                "qq_uin": "123456789",
                "paths": {"reports_dir": "custom/reports"},
                "onebot": {"db_path": "data/onebot/custom.db"},
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(paths.config_file, path_base=paths.local_root)

    assert cfg.paths.decrypted_dir == paths.data_dir / "decrypted"
    assert cfg.paths.reports_dir == paths.local_root / "custom" / "reports"
    assert cfg.paths.state_file == paths.data_dir / "state.json"
    assert cfg.onebot.db_path == paths.data_dir / "onebot" / "custom.db"


def test_legacy_migration_copies_config_and_data_once_without_rewriting_config(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "legacy"
    (legacy / "data" / "reports").mkdir(parents=True)
    config_bytes = b'qq_uin: "123456789"\npaths:\n  reports_dir: data/reports\n'
    (legacy / "config.yaml").write_bytes(config_bytes)
    (legacy / "data" / "reports" / "latest.md").write_text(
        "legacy report", encoding="utf-8"
    )
    paths = _layout(tmp_path)

    first = migrate_legacy_layout(legacy, paths)
    second = migrate_legacy_layout(legacy, paths)

    assert first.config_copied is True
    assert first.data_files_copied == 1
    assert first.conflicts == ()
    assert paths.config_file.read_bytes() == config_bytes
    assert (paths.data_dir / "reports" / "latest.md").read_text(encoding="utf-8") == "legacy report"
    assert second.config_copied is False
    assert second.data_files_copied == 0
    assert second.already_present == 2
    assert second.conflicts == ()

    cfg = load_config(paths.config_file, path_base=paths.local_root)
    assert cfg.paths.reports_dir == paths.data_dir / "reports"


def test_legacy_migration_never_overwrites_different_destination_files(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "legacy"
    (legacy / "data").mkdir(parents=True)
    (legacy / "config.yaml").write_text("qq_uin: legacy\n", encoding="utf-8")
    (legacy / "data" / "state.json").write_text("legacy", encoding="utf-8")

    paths = _layout(tmp_path)
    paths.ensure_directories()
    paths.config_file.write_text("qq_uin: current\n", encoding="utf-8")
    (paths.data_dir / "state.json").write_text("current", encoding="utf-8")

    result = migrate_legacy_layout(legacy, paths)

    assert paths.config_file.read_text(encoding="utf-8") == "qq_uin: current\n"
    assert (paths.data_dir / "state.json").read_text(encoding="utf-8") == "current"
    assert result.config_copied is False
    assert result.data_files_copied == 0
    assert set(result.conflicts) == {"config.yaml", "data/state.json"}


def test_legacy_migration_rejects_symbolic_links(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    (legacy / "data").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = legacy / "data" / "linked.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前 Windows 环境不允许创建符号链接")

    with pytest.raises(DesktopPathError, match="符号链接"):
        migrate_legacy_layout(legacy, _layout(tmp_path))


class _FakeRunner:
    def snapshot(self) -> dict[str, Any]:
        return {
            "last_run": None,
            "last_skipped_at": None,
            "last_skipped_reason": None,
            "job": {"state": "idle", "message": "就绪"},
        }


class _FakeScheduler:
    def __init__(self) -> None:
        self.config = ScheduleConfig()

    def snapshot(self) -> dict[str, Any]:
        return {
            "config": to_api_payload(self.config),
            "running": True,
            "next_run_at": None,
            "next_run_text": "未启用",
            "config_errors": {},
        }

    def apply(self, schedule: ScheduleConfig) -> None:
        self.config = schedule


def _request(
    server: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    host, port = server.server_address
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request_headers = dict(headers or {})
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json")
    connection = http.client.HTTPConnection(host, port, timeout=5)
    try:
        connection.request(
            method, path, body=body, headers=request_headers
        )
        response = connection.getresponse()
        return (
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read(),
        )
    finally:
        connection.close()


def test_web_schedule_api_reports_and_writes_the_injected_config_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _layout(tmp_path)
    paths.ensure_directories()
    paths.config_file.write_text(
        "qq_uin: '123456789'\nschedule:\n  enabled: false\n",
        encoding="utf-8",
    )
    fallback = tmp_path / "must-not-be-written.yaml"
    fallback.write_text("sentinel: true\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", fallback)

    cfg = load_config(paths.config_file, path_base=paths.local_root)
    cfg.web.host = "127.0.0.1"
    cfg.web.port = 0
    scheduler = _FakeScheduler()
    server = start_web_server(
        cfg,
        open_browser=False,
        background=True,
        runner=_FakeRunner(),
        scheduler=scheduler,
        config_path=paths.config_file,
    )
    try:
        bootstrap_path = server.bootstrap_url.removeprefix(server.origin)
        status, bootstrap_headers, _ = _request(
            server, "GET", bootstrap_path
        )
        assert status == 303
        cookie = bootstrap_headers["set-cookie"].split(";", 1)[0]

        status, _, index = _request(
            server, "GET", "/", headers={"Cookie": cookie}
        )
        assert status == 200
        marker = b'<meta name="qqdigest-csrf" content="'
        csrf = index.split(marker, 1)[1].split(b'"', 1)[0].decode("ascii")

        status, _, body = _request(
            server,
            "GET",
            "/api/schedule",
            headers={"Cookie": cookie},
        )
        snapshot = json.loads(body)
        assert status == 200
        assert snapshot["config_path"] == str(paths.config_file)

        status, _, body = _request(
            server,
            "PUT",
            "/api/schedule",
            {"enabled": True},
            headers={
                "Cookie": cookie,
                "Origin": server.origin,
                "X-CSRF-Token": csrf,
            },
        )
        updated = json.loads(body)
        assert status == 200, updated
        assert yaml.safe_load(paths.config_file.read_text(encoding="utf-8"))["schedule"][
            "enabled"
        ] is True
        assert fallback.read_text(encoding="utf-8") == "sentinel: true\n"
    finally:
        server.shutdown()
        server.server_close()


def _create_windows_junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows junction test")
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if completed.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建 junction")


def test_desktop_layout_and_legacy_migration_reject_windows_junctions(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")

    paths = _layout(tmp_path)
    paths.roaming_root.parent.mkdir(parents=True)
    _create_windows_junction(paths.roaming_root, outside)
    with pytest.raises(DesktopPathError, match="联接"):
        paths.ensure_directories()
    paths.roaming_root.rmdir()

    legacy = tmp_path / "legacy"
    (legacy / "data").mkdir(parents=True)
    _create_windows_junction(legacy / "data" / "linked", outside)
    with pytest.raises(DesktopPathError, match="联接"):
        migrate_legacy_layout(legacy, _layout(tmp_path))
