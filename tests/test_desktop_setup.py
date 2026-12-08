"""First-run desktop detection, config creation, and safe legacy import."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from qq_digest.config import load_config
from qq_digest.desktop.paths import DesktopPaths
from qq_digest.desktop.setup import (
    SETUP_MESSAGE_PREFIX,
    DesktopSetupError,
    _executable_from_registry_value,
    create_desktop_config,
    discover_qq_accounts,
    discover_qq_installations,
    execute_setup_request,
    probe_ollama,
    run_desktop_setup,
)


def _paths(tmp_path: Path) -> DesktopPaths:
    return DesktopPaths.from_environment(
        {
            "APPDATA": str(tmp_path / "Roaming"),
            "LOCALAPPDATA": str(tmp_path / "Local"),
        }
    )


def test_discover_qq_accounts_only_returns_safe_numeric_directories(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Tencent Files"
    database = root / "123456789" / "nt_qq" / "nt_db"
    database.mkdir(parents=True)
    (root / "not-an-account").mkdir()
    (root / "123").mkdir()
    second = root / "987654321"
    second.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "111111111"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        link = None

    accounts = discover_qq_accounts([root, root, tmp_path / "missing"])

    assert [(item.uin, item.has_database) for item in accounts] == [
        ("123456789", True),
        ("987654321", False),
    ]
    assert all(item.tencent_files_root == root for item in accounts)
    if link is not None:
        assert all(item.uin != "111111111" for item in accounts)


@pytest.mark.parametrize(
    "value, expected",
    [
        (r"F:\QQNT\QQ.exe,0", r"F:\QQNT\QQ.exe"),
        (r'"F:\QQNT\Uninstall.exe"', r"F:\QQNT\Uninstall.exe"),
        (r'"F:\QQNT\Uninstall.exe" /S', r"F:\QQNT\Uninstall.exe"),
        ("F:\\QQNT", "F:\\QQNT"),
        ("", ""),
        (None, ""),
    ],
)
def test_registry_value_drops_quotes_and_icon_index(
    value: object, expected: str
) -> None:
    assert _executable_from_registry_value(value) == expected


def test_discover_qq_installations_falls_back_to_registry_and_running_qq(
    tmp_path: Path,
) -> None:
    program_files = tmp_path / "Program Files"
    default_exe = program_files / "Tencent" / "QQNT" / "QQ.exe"
    default_exe.parent.mkdir(parents=True)
    default_exe.write_bytes(b"")
    other_drive = tmp_path / "QQNT" / "QQ.exe"
    other_drive.parent.mkdir(parents=True)
    other_drive.write_bytes(b"")
    portable = tmp_path / "portable" / "QQ.exe"
    portable.parent.mkdir(parents=True)
    portable.write_bytes(b"")
    uninstaller = tmp_path / "portable" / "Uninstall.exe"
    uninstaller.write_bytes(b"")

    found = discover_qq_installations(
        {"ProgramFiles": str(program_files)},
        registry_probe=lambda: [
            other_drive,
            other_drive,
            uninstaller,
            tmp_path / "missing" / "QQ.exe",
        ],
        process_probe=lambda: [portable],
    )

    assert found == [default_exe, other_drive, portable]


def test_discover_qq_installations_survives_failing_fallbacks() -> None:
    def unavailable() -> list[Path]:
        raise OSError("probe unavailable")

    assert (
        discover_qq_installations(
            {}, registry_probe=unavailable, process_probe=unavailable
        )
        == []
    )


class _Response:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        return self.payload


def test_probe_ollama_validates_loopback_and_lists_models() -> None:
    calls: list[tuple[str, float]] = []

    def get(url: str, *, timeout: float) -> _Response:
        calls.append((url, timeout))
        return _Response(
            {"models": [{"name": "qwen3:8b"}, {"model": "gemma3:4b"}]}
        )

    result = probe_ollama("http://127.0.0.1:11434", request_get=get)

    assert result.reachable is True
    assert result.models == ("gemma3:4b", "qwen3:8b")
    assert result.error is None
    assert calls == [("http://127.0.0.1:11434/api/tags", 2.0)]

    with pytest.raises(DesktopSetupError, match="本机回环"):
        probe_ollama("http://attacker.example:11434", request_get=get)


def test_probe_ollama_returns_bounded_error_instead_of_raising() -> None:
    def fail(_url: str, *, timeout: float) -> Any:
        raise OSError("connection refused: token=secret")

    result = probe_ollama("http://localhost:11434", request_get=fail)

    assert result.reachable is False
    assert result.models == ()
    assert result.error is not None
    assert len(result.error) <= 300
    assert "secret" not in result.error


def test_create_desktop_config_is_atomic_private_and_never_overwrites(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    tencent = tmp_path / "Tencent Files"
    (tencent / "123456789").mkdir(parents=True)

    result = create_desktop_config(
        paths,
        {
            "qq_uin": "123456789",
            "tencent_files_dir": str(tencent),
            "ollama_base_url": "http://127.0.0.1:11434",
            "ollama_model": "qwen3:8b",
        },
    )

    assert result == {"created": True, "qq_uin": "123456789"}
    raw = yaml.safe_load(paths.config_file.read_text(encoding="utf-8"))
    assert raw["qq_uin"] == "123456789"
    assert raw["tencent_files_dir"] == str(tencent)
    assert raw["onebot"]["mode"] == "reverse_ws"
    assert raw["onebot"]["access_token"]
    assert raw["onebot"]["access_token"] not in json.dumps(result)
    assert raw["web"] == {
        "host": "127.0.0.1",
        "port": 0,
        "open_browser": False,
    }
    # 默认数据源为 local：读日常登录的 QQ，免第二个号、免扫码，NapCat 不启用。
    assert raw["schedule"]["source"] == "local"
    assert raw["onebot"]["enabled"] is False
    # 默认后端为本机 ollama；云端子配置写默认值备用（未填 key）。
    assert raw["llm"]["provider"] == "ollama"
    assert raw["llm"]["openai"]["api_key"] == ""

    cfg = load_config(paths.config_file, path_base=paths.local_root)
    assert cfg.qq_uin == "123456789"
    assert cfg.onebot.db_path == paths.data_dir / "onebot" / "messages.db"

    before = paths.config_file.read_bytes()
    with pytest.raises(DesktopSetupError, match="已存在"):
        create_desktop_config(
            paths,
            {
                "qq_uin": "987654321",
                "ollama_base_url": "http://127.0.0.1:11434",
                "ollama_model": "gemma3:4b",
            },
        )
    assert paths.config_file.read_bytes() == before


def test_create_desktop_config_records_onebot_source_when_selected(
    tmp_path: Path,
) -> None:
    """选实时接入时，schedule.source 走 onebot、NapCat 启用。"""
    paths = _paths(tmp_path)
    tencent = tmp_path / "Tencent Files"
    (tencent / "123456789").mkdir(parents=True)

    create_desktop_config(
        paths,
        {
            "qq_uin": "123456789",
            "tencent_files_dir": str(tencent),
            "data_source": "onebot",
        },
    )

    raw = yaml.safe_load(paths.config_file.read_text(encoding="utf-8"))
    assert raw["schedule"]["source"] == "onebot"
    assert raw["onebot"]["enabled"] is True


def test_create_desktop_config_writes_cloud_backend_without_leaking_key(
    tmp_path: Path,
) -> None:
    """选云端后端时写入 llm.openai，且 API Key 不出现在返回给渲染层的结果里。"""
    paths = _paths(tmp_path)
    tencent = tmp_path / "Tencent Files"
    (tencent / "123456789").mkdir(parents=True)

    result = create_desktop_config(
        paths,
        {
            "qq_uin": "123456789",
            "tencent_files_dir": str(tencent),
            "llm_provider": "openai",
            "openai_base_url": "https://api.deepseek.com",
            "openai_api_key": "sk-secret-value",
            "openai_model": "deepseek-chat",
        },
    )

    assert "sk-secret-value" not in json.dumps(result)
    raw = yaml.safe_load(paths.config_file.read_text(encoding="utf-8"))
    assert raw["llm"]["provider"] == "openai"
    assert raw["llm"]["openai"]["base_url"] == "https://api.deepseek.com"
    assert raw["llm"]["openai"]["model"] == "deepseek-chat"
    assert raw["llm"]["openai"]["api_key"] == "sk-secret-value"

    cfg = load_config(paths.config_file, path_base=paths.local_root)
    assert cfg.llm.provider == "openai"
    assert cfg.llm.openai.api_key == "sk-secret-value"


def test_create_desktop_config_requires_key_for_cloud_backend(tmp_path: Path) -> None:
    """选云端后端却不填 Key 时，明确拒绝，而不是留到第一轮总结才 401。"""
    paths = _paths(tmp_path)
    tencent = tmp_path / "Tencent Files"
    (tencent / "123456789").mkdir(parents=True)

    with pytest.raises(DesktopSetupError, match="API Key"):
        create_desktop_config(
            paths,
            {
                "qq_uin": "123456789",
                "tencent_files_dir": str(tencent),
                "llm_provider": "openai",
            },
        )


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"qq_uin": "abc"}, "QQ 号"),
        ({"qq_uin": "123456789", "unknown": True}, "未知字段"),
        (
            {
                "qq_uin": "123456789",
                "ollama_base_url": "file:///etc/passwd",
            },
            "Ollama",
        ),
        (
            {"qq_uin": "123456789", "tencent_files_dir": "relative"},
            "绝对路径",
        ),
    ],
)
def test_create_desktop_config_rejects_untrusted_payloads(
    tmp_path: Path,
    payload: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(DesktopSetupError, match=message):
        create_desktop_config(_paths(tmp_path), payload)


def test_setup_request_probes_and_migrates_without_overwriting(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    root = tmp_path / "Tencent Files"
    (root / "123456789" / "nt_qq" / "nt_db").mkdir(parents=True)
    legacy = tmp_path / "legacy"
    (legacy / "data").mkdir(parents=True)
    (legacy / "config.yaml").write_text("qq_uin: legacy\n", encoding="utf-8")
    (legacy / "data" / "state.json").write_text("old", encoding="utf-8")

    probe = execute_setup_request(
        {"action": "probe", "ollama_base_url": "http://127.0.0.1:11434"},
        paths=paths,
        tencent_roots=[root],
        qq_process_probe=lambda: [101, 102],
        qq_install_probe=lambda: [tmp_path / "QQ.exe"],
        request_get=lambda _url, timeout: _Response(
            {"models": [{"name": "qwen3:8b"}]}
        ),
    )

    assert probe["configured"] is False
    assert probe["qq"]["running"] is True
    assert probe["qq"]["process_count"] == 2
    assert probe["qq"]["installed"] is True
    assert probe["qq"]["accounts"][0]["uin"] == "123456789"
    assert probe["ollama"]["reachable"] is True

    migrated = execute_setup_request(
        {"action": "migrate", "legacy_root": str(legacy)}, paths=paths
    )
    assert migrated["migration"]["config_copied"] is True
    assert migrated["migration"]["data_files_copied"] == 1
    assert paths.config_file.read_text(encoding="utf-8") == "qq_uin: legacy\n"


def test_setup_cli_uses_prefixed_single_response(tmp_path: Path) -> None:
    environment = {
        "APPDATA": str(tmp_path / "Roaming"),
        "LOCALAPPDATA": str(tmp_path / "Local"),
    }
    output = io.StringIO()

    code = run_desktop_setup(
        environment=environment,
        input_stream=io.StringIO(
            json.dumps(
                {
                    "action": "commit",
                    "config": {
                        "qq_uin": "123456789",
                        "ollama_base_url": "http://127.0.0.1:11434",
                        "ollama_model": "qwen3:8b",
                    },
                }
            )
        ),
        output_stream=output,
    )

    assert code == 0
    line = output.getvalue().strip()
    assert line.startswith(SETUP_MESSAGE_PREFIX)
    message = json.loads(line.removeprefix(SETUP_MESSAGE_PREFIX))
    assert message == {
        "ok": True,
        "result": {"created": True, "qq_uin": "123456789"},
    }


def test_setup_cli_decodes_utf8_stdin_under_an_ansi_locale(tmp_path: Path) -> None:
    """Electron always writes UTF-8, so the locale code page must not decode stdin.

    A relocated Documents folder such as ``F:\\我的文档\\Documents`` reaches commit as
    mojibake once the ANSI code page wins, and setup then rejects a directory that
    plainly exists. Only a real subprocess exercises the interpreter's stdin codec.
    """
    root = tmp_path / "我的文档" / "Documents" / "Tencent Files"
    (root / "123456789" / "nt_qq" / "nt_db").mkdir(parents=True)
    request = {
        "action": "commit",
        "config": {
            "qq_uin": "123456789",
            "tencent_files_dir": str(root),
            "ollama_base_url": "http://127.0.0.1:11434",
            "ollama_model": "qwen3:8b",
        },
    }

    completed = subprocess.run(
        [sys.executable, "-m", "qq_digest", "desktop-setup"],
        input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(Path(__file__).resolve().parents[1]),
        env={
            **os.environ,
            "APPDATA": str(tmp_path / "Roaming"),
            "LOCALAPPDATA": str(tmp_path / "Local"),
            "PYTHONIOENCODING": "gbk",
        },
        timeout=180,
        check=False,
    )

    responses = [
        line
        for line in completed.stdout.decode("utf-8").splitlines()
        if line.startswith(SETUP_MESSAGE_PREFIX)
    ]
    assert len(responses) == 1
    message = json.loads(responses[0].removeprefix(SETUP_MESSAGE_PREFIX))
    assert message == {
        "ok": True,
        "result": {"created": True, "qq_uin": "123456789"},
    }
    written = yaml.safe_load(
        (tmp_path / "Roaming" / "QQDigest" / "config.yaml").read_text(encoding="utf-8")
    )
    assert written["tencent_files_dir"] == str(root)
