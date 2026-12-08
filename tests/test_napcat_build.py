"""NapCat 固定工具链、完整发布根与隔离构建测试。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.build_napcat import (
    BuildError,
    _retry_filesystem_operation,
    build_environment,
    build_napcat,
    check_toolchain,
    command_argv,
    main,
    validate_release_root,
)
from scripts.verify_napcat_source import calculate_tree_digest, load_manifest

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "third_party" / "napcat.lock.json"
SOURCE_PATH = ROOT / "third_party" / "napcat"
requires_napcat_source = pytest.mark.skipif(
    not SOURCE_PATH.is_dir(), reason="NapCat source can be installed using third_party/README.md"
)


class RecordingRunner:
    def __init__(self, versions: dict[tuple[str, ...], str] | None = None) -> None:
        self.versions = versions or {}
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"argv": argv, **kwargs})
        stdout = self.versions.get(tuple(argv), "")
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")


def test_manifest_commands_are_executed_without_a_shell() -> None:
    manifest = load_manifest(MANIFEST_PATH)
    assert [command_argv(item) for item in manifest["build"]["commands"]] == [
        ["pnpm", "install", "--frozen-lockfile"],
        ["pnpm", "--filter", "napcat-webui-frontend", "run", "build"],
        ["pnpm", "run", "build:shell"],
        ["pnpm", "--filter", "napcat-plugin-builtin", "run", "build"],
    ]


def test_toolchain_versions_must_match_exactly() -> None:
    manifest = load_manifest(MANIFEST_PATH)
    good = RecordingRunner(
        {("node", "--version"): "v20.19.5\n", ("pnpm", "--version"): "9.15.9\n"}
    )
    check_toolchain(manifest, runner=good)

    wrong = RecordingRunner(
        {("node", "--version"): "v24.14.0\n", ("pnpm", "--version"): "9.15.9\n"}
    )
    with pytest.raises(BuildError, match=r"Node.*20\.19\.5.*24\.14\.0"):
        check_toolchain(manifest, runner=wrong)


def test_build_environment_pins_version_and_ci_mode() -> None:
    manifest = load_manifest(MANIFEST_PATH)
    env = build_environment(manifest, {"PATH": "test-path", "NAPCAT_VERSION": "latest"})

    assert env["PATH"] == "test-path"
    assert env["CI"] == "1"
    assert env["NAPCAT_VERSION"] == "4.18.13"
    assert env["SOURCE_DATE_EPOCH"] == "0"


@requires_napcat_source
def test_verify_only_does_not_modify_the_external_snapshot(capsys: pytest.CaptureFixture[str]) -> None:
    before = calculate_tree_digest(SOURCE_PATH)

    assert main(["--verify-only"]) == 0

    assert calculate_tree_digest(SOURCE_PATH) == before
    assert "源码校验通过" in capsys.readouterr().out


def _fake_shell_dist(workspace: Path) -> Path:
    dist = workspace / "packages" / "napcat-shell" / "dist"
    for directory in ("worker", "native", "static", "config"):
        (dist / directory).mkdir(parents=True, exist_ok=True)
    (dist / "napcat.mjs").write_text("built", encoding="utf-8")
    (dist / "worker" / "conoutSocketWorker.mjs").write_text("worker", encoding="utf-8")
    (dist / "native" / "binding.node").write_bytes(b"native")
    (dist / "static" / "index.html").write_text("ui", encoding="utf-8")
    (dist / "config" / "napcat.json").write_text("{}", encoding="utf-8")
    (dist / "package.json").write_text(
        '{"name":"napcat","dependencies":{"express":"^5.0.0","ws":"^8.18.3"}}',
        encoding="utf-8",
    )
    return dist


@requires_napcat_source
def test_build_runs_in_copy_and_exports_complete_release_root(tmp_path: Path) -> None:
    """假 runner 模拟上游命令，证明完整发布根来自隔离副本。"""
    manifest = load_manifest(MANIFEST_PATH)
    output = tmp_path / "output"
    runner = RecordingRunner(
        {("node", "--version"): "v20.19.5", ("pnpm", "--version"): "9.15.9"}
    )

    def build_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = runner(argv, **kwargs)
        cwd = Path(kwargs.get("cwd", tmp_path))
        if argv == ["pnpm", "run", "build:shell"]:
            _fake_shell_dist(cwd)
        if argv[:2] == ["pnpm", "install"] and "--prod" in argv:
            for package in ("express", "ws"):
                target = cwd / "node_modules" / package
                target.mkdir(parents=True, exist_ok=True)
                (target / "package.json").write_text(
                    f'{{"name":"{package}","version":"1.0.0"}}', encoding="utf-8"
                )
        return result

    before = calculate_tree_digest(SOURCE_PATH)
    result = build_napcat(
        source_path=SOURCE_PATH,
        output_path=output,
        manifest=manifest,
        runner=build_runner,
    )

    assert result == output
    assert (output / "napcat.mjs").read_text(encoding="utf-8") == "built"
    assert (output / "NapCatWinBootMain.exe").is_file()
    assert (output / "NapCatWinBootHook.dll").is_file()
    assert (output / "static" / "index.html").is_file()
    assert (output / "native" / "binding.node").is_file()
    assert (output / "node_modules" / "express" / "package.json").is_file()
    assert (output / "node_modules" / "ws" / "package.json").is_file()
    validate_release_root(output)
    assert calculate_tree_digest(SOURCE_PATH) == before

    build_calls = [call for call in runner.calls if call["argv"][0] == "pnpm" and "cwd" in call]
    assert [call["argv"] for call in build_calls[:-1]] == [
        command_argv(command) for command in manifest["build"]["commands"]
    ]
    assert build_calls[-1]["argv"] == [
        "pnpm",
        "install",
        "--prod",
        "--frozen-lockfile",
        "--ignore-scripts",
        "--config.node-linker=hoisted",
    ]
    assert all(Path(call["cwd"]) != SOURCE_PATH for call in build_calls)
    assert all(call["shell"] is False for call in build_calls)


def test_release_root_rejects_missing_or_linked_assets(tmp_path: Path) -> None:
    root = _fake_shell_dist(tmp_path)
    (root / "NapCatWinBootMain.exe").write_bytes(b"exe")
    (root / "NapCatWinBootHook.dll").write_bytes(b"dll")
    for package in ("express", "ws"):
        target = root / "node_modules" / package
        target.mkdir(parents=True)
        (target / "package.json").write_text("{}", encoding="utf-8")
    validate_release_root(root)

    (root / "worker" / "conoutSocketWorker.mjs").unlink()
    with pytest.raises(BuildError, match="必要文件"):
        validate_release_root(root)


@requires_napcat_source
def test_production_lock_is_pruned_to_fixed_root_dependency_closure(tmp_path: Path) -> None:
    import yaml

    from scripts.build_napcat import write_production_lockfile

    output = tmp_path / "pnpm-lock.yaml"
    count = write_production_lockfile(SOURCE_PATH / "pnpm-lock.yaml", output)
    document = yaml.safe_load(output.read_text(encoding="utf-8"))

    assert 2 <= count < 200
    assert set(document["importers"]) == {"."}
    assert "devDependencies" not in document["importers"]["."]
    assert set(document["importers"]["."]["dependencies"]) == {"express", "ws"}
    assert set(document["snapshots"]) == set(document["packages"])
    for snapshot in document["snapshots"].values():
        for section in ("dependencies", "optionalDependencies"):
            for name, version in snapshot.get(section, {}).items():
                assert f"{name}@{version}" in document["snapshots"]


def test_transient_filesystem_locks_are_retried_but_other_errors_fail_fast() -> None:
    attempts = 0
    delays: list[float] = []

    def transient_operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError(13, "temporarily locked")
        return "published"

    assert _retry_filesystem_operation(
        transient_operation,
        attempts=4,
        delay_seconds=0.25,
        sleeper=delays.append,
    ) == "published"
    assert attempts == 3
    assert delays == [0.25, 0.5]

    permanent_attempts = 0

    def permanent_operation() -> None:
        nonlocal permanent_attempts
        permanent_attempts += 1
        raise FileNotFoundError(2, "missing")

    with pytest.raises(FileNotFoundError):
        _retry_filesystem_operation(
            permanent_operation,
            attempts=4,
            sleeper=lambda _delay: None,
        )
    assert permanent_attempts == 1


def _complete_release_root(root: Path) -> Path:
    release = _fake_shell_dist(root)
    (release / "NapCatWinBootMain.exe").write_bytes(b"exe")
    (release / "NapCatWinBootHook.dll").write_bytes(b"dll")
    for package in ("express", "ws"):
        target = release / "node_modules" / package
        target.mkdir(parents=True)
        (target / "package.json").write_text("{}", encoding="utf-8")
    validate_release_root(release)
    return release


@pytest.mark.parametrize(
    "relative",
    [
        "NapCatWinBootMain.exe",
        "NapCatWinBootHook.dll",
        "napcat.mjs",
        "worker/conoutSocketWorker.mjs",
        "config/napcat.json",
        "package.json",
        "node_modules/express/package.json",
        "node_modules/ws/package.json",
    ],
)
def test_release_root_rejects_each_missing_required_file(
    tmp_path: Path,
    relative: str,
) -> None:
    release = _complete_release_root(tmp_path)
    (release / relative).unlink()
    with pytest.raises(BuildError, match="必要文件"):
        validate_release_root(release)


@pytest.mark.parametrize("relative", ["native", "static"])
def test_release_root_rejects_empty_or_wrong_type_resource_directories(
    tmp_path: Path,
    relative: str,
) -> None:
    release = _complete_release_root(tmp_path)
    target = release / relative
    shutil.rmtree(target)
    target.mkdir()
    with pytest.raises(BuildError, match="必要资源"):
        validate_release_root(release)

    target.rmdir()
    target.write_text("not-a-directory", encoding="utf-8")
    with pytest.raises(BuildError, match="必要资源"):
        validate_release_root(release)
