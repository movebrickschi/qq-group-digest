"""Unified desktop runtime lifecycle and sidecar protocol."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from websockets.sync.client import connect as ws_sync_connect

from qq_digest.config import AppConfig
from qq_digest.desktop.runtime import (
    RUNTIME_MESSAGE_PREFIX,
    DesktopRuntime,
    DesktopRuntimeError,
    NapCatResolution,
    run_desktop_runtime,
    serve_runtime_protocol,
)
from qq_digest.onebot.service import OneBotService


class FakeRunner:
    def __init__(self) -> None:
        self.wait_calls: list[float | None] = []

    def snapshot(self) -> dict[str, Any]:
        return {
            "job": {"state": "idle", "message": "就绪"},
            "last_run": None,
            "skipped": 0,
            "last_skipped_at": None,
            "last_skipped_reason": None,
        }

    def wait_idle(self, timeout: float | None = None) -> bool:
        self.wait_calls.append(timeout)
        return True


class FakeScheduler:
    def __init__(self) -> None:
        self.start_calls = 0
        self.shutdown_calls: list[bool] = []

    def start(self) -> None:
        self.start_calls += 1

    def shutdown(self, wait: bool = True) -> None:
        self.shutdown_calls.append(wait)

    def snapshot(self) -> dict[str, Any]:
        return {
            "config": {"enabled": False},
            "running": False,
            "next_run_at": None,
            "next_run_text": "未启用",
            "config_errors": {},
        }


class FakeOneBotService:
    def __init__(self) -> None:
        self.start_calls: list[float] = []
        self.stop_calls: list[float] = []
        self.started = False

    def start(self, timeout: float = 10.0) -> None:
        self.start_calls.append(timeout)
        self.started = True

    def stop(self, timeout: float = 10.0) -> None:
        self.stop_calls.append(timeout)
        self.started = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": "listening" if self.started else "stopped",
            "ready": self.started,
            "connected": False,
            "mode": "reverse_ws",
            "endpoint": "ws://127.0.0.1:43123/",
            "self_id": None,
            "error": None,
            "received": 0,
            "stored": 0,
            "skipped": 0,
        }


class FakeWebServer:
    origin = "http://127.0.0.1:45123"
    bootstrap_url = (
        "http://127.0.0.1:45123/__qqdigest_bootstrap?token=bootstrap-secret"
    )

    def __init__(self) -> None:
        self.shutdown_calls = 0
        self.close_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def server_close(self) -> None:
        self.close_calls += 1


def _runtime(tmp_path: Path) -> tuple[
    DesktopRuntime,
    FakeRunner,
    FakeScheduler,
    FakeOneBotService,
    FakeWebServer,
    dict[str, Any],
]:
    cfg = AppConfig(qq_uin="123456789")
    cfg.web.port = 8090
    cfg.onebot.port = 8082
    config_path = tmp_path / "config.yaml"
    config_path.write_text("qq_uin: '123456789'\n", encoding="utf-8")
    runner = FakeRunner()
    scheduler = FakeScheduler()
    onebot = FakeOneBotService()
    server = FakeWebServer()
    web_call: dict[str, Any] = {}

    def start_web(local_cfg: AppConfig, **kwargs: Any) -> FakeWebServer:
        web_call["cfg"] = local_cfg
        web_call.update(kwargs)
        return server

    runtime = DesktopRuntime(
        cfg,
        config_path=config_path,
        runner=runner,
        scheduler=scheduler,
        onebot_service=onebot,
        web_starter=start_web,
    )
    return runtime, runner, scheduler, onebot, server, web_call


def test_runtime_integrates_dynamic_services_and_json_snapshot(
    tmp_path: Path,
) -> None:
    runtime, runner, scheduler, onebot, server, web_call = _runtime(tmp_path)

    snapshot = runtime.start()

    assert scheduler.start_calls == 1
    assert onebot.start_calls == [10.0]
    assert web_call["cfg"].web.host == "127.0.0.1"
    assert web_call["cfg"].web.port == 0
    assert web_call["cfg"].onebot.host == "127.0.0.1"
    assert web_call["cfg"].onebot.port == 0
    assert web_call["background"] is True
    assert web_call["open_browser"] is False
    assert web_call["runner"] is runner
    assert web_call["scheduler"] is scheduler
    assert web_call["announce_url"] is False
    assert snapshot["state"] == "running"
    assert snapshot["ready"] is True
    assert snapshot["web"] == {
        "ready": True,
        "origin": server.origin,
        "bootstrap_url": server.bootstrap_url,
    }
    assert snapshot["onebot"]["endpoint"] == "ws://127.0.0.1:43123/"
    assert snapshot["scheduler"]["next_run_text"] == "未启用"
    assert snapshot["jobs"]["job"]["state"] == "idle"
    json.dumps(snapshot, ensure_ascii=False)

    runtime.stop()


def test_runtime_stop_is_graceful_and_idempotent(tmp_path: Path) -> None:
    runtime, runner, scheduler, onebot, server, _ = _runtime(tmp_path)
    runtime.start()

    first = runtime.stop(timeout=2.5)
    second = runtime.stop(timeout=2.5)

    assert first["state"] == "stopped"
    assert second["state"] == "stopped"
    assert scheduler.shutdown_calls == [False]
    assert server.shutdown_calls == 1
    assert server.close_calls == 1
    assert runner.wait_calls == [2.5]
    assert onebot.stop_calls == [2.5]


def test_runtime_start_failure_rolls_back_started_components(
    tmp_path: Path,
) -> None:
    cfg = AppConfig(qq_uin="123456789")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("qq_uin: '123456789'\n", encoding="utf-8")
    runner = FakeRunner()
    scheduler = FakeScheduler()
    onebot = FakeOneBotService()

    def fail_web(_cfg: AppConfig, **_kwargs: Any) -> Any:
        raise OSError("端口绑定失败")

    runtime = DesktopRuntime(
        cfg,
        config_path=config_path,
        runner=runner,
        scheduler=scheduler,
        onebot_service=onebot,
        web_starter=fail_web,
    )

    with pytest.raises(DesktopRuntimeError, match="端口绑定失败"):
        runtime.start()

    snapshot = runtime.snapshot()
    assert snapshot["state"] == "error"
    assert "端口绑定失败" in snapshot["error"]
    assert scheduler.shutdown_calls == [False]
    assert onebot.stop_calls == [10.0]


class FakeProtocolRuntime:
    def __init__(self) -> None:
        self.state = "created"
        self.stop_calls = 0

    def start(self) -> dict[str, Any]:
        self.state = "running"
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return {"state": self.state, "ready": self.state == "running"}

    def stop(self) -> dict[str, Any]:
        self.stop_calls += 1
        self.state = "stopped"
        return self.snapshot()


def test_runtime_protocol_emits_prefixed_json_and_handles_commands() -> None:
    runtime = FakeProtocolRuntime()
    commands = io.StringIO(
        '{"command":"snapshot"}\n'
        '{"command":"unknown"}\n'
        '{"command":"shutdown"}\n'
    )
    output = io.StringIO()

    code = serve_runtime_protocol(
        runtime, input_stream=commands, output_stream=output
    )

    assert code == 0
    messages = []
    for line in output.getvalue().splitlines():
        assert line.startswith(RUNTIME_MESSAGE_PREFIX)
        messages.append(json.loads(line.removeprefix(RUNTIME_MESSAGE_PREFIX)))
    assert [message["event"] for message in messages] == [
        "ready",
        "snapshot",
        "error",
        "stopped",
    ]
    assert messages[0]["snapshot"]["state"] == "running"
    assert messages[2]["error"] == "未知命令"
    assert runtime.stop_calls == 1


def test_real_onebot_service_binds_dynamic_reverse_ws_and_stops(
    tmp_path: Path,
) -> None:
    cfg = AppConfig(qq_uin="123456789")
    cfg.onebot.mode = "reverse_ws"
    cfg.onebot.host = "127.0.0.1"
    cfg.onebot.port = 0
    cfg.onebot.enable_http_webhook = True
    cfg.onebot.http_port = 0
    cfg.onebot.db_path = tmp_path / "onebot" / "messages.db"
    service = OneBotService(cfg)

    try:
        service.start(timeout=5.0)
        snapshot = service.snapshot()
        endpoint = urlparse(snapshot["endpoint"])
        http_endpoint = urlparse(snapshot["http_endpoint"])
        assert snapshot["state"] == "listening"
        assert snapshot["ready"] is True
        assert snapshot["connected"] is False
        assert endpoint.hostname == "127.0.0.1"
        assert endpoint.port is not None and endpoint.port > 0
        assert http_endpoint.hostname == "127.0.0.1"
        assert http_endpoint.port is not None and http_endpoint.port > 0

        with ws_sync_connect(
            snapshot["endpoint"],
            additional_headers={"X-Self-ID": "123456789"},
        ):
            deadline = time.monotonic() + 2.0
            connected = service.snapshot()
            while not connected["connected"] and time.monotonic() < deadline:
                time.sleep(0.01)
                connected = service.snapshot()
            assert connected["state"] == "connected"
            assert connected["connected"] is True
            assert connected["self_id"] == "123456789"

        json.dumps(snapshot, ensure_ascii=False)
    finally:
        service.stop(timeout=5.0)

    assert service.snapshot()["state"] == "stopped"
    service.stop(timeout=5.0)


def test_desktop_runtime_cli_uses_appdata_and_emits_real_ready_snapshot(
    tmp_path: Path,
) -> None:
    environment = {
        "APPDATA": str(tmp_path / "Roaming"),
        "LOCALAPPDATA": str(tmp_path / "Local"),
    }
    config_dir = tmp_path / "Roaming" / "QQDigest"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "qq_uin: '123456789'\nonebot:\n  mode: reverse_ws\n",
        encoding="utf-8",
    )
    output = io.StringIO()

    code = run_desktop_runtime(
        environment=environment,
        input_stream=io.StringIO('{"command":"shutdown"}\n'),
        output_stream=output,
    )

    assert code == 0
    messages = [
        json.loads(line.removeprefix(RUNTIME_MESSAGE_PREFIX))
        for line in output.getvalue().splitlines()
        if line.startswith(RUNTIME_MESSAGE_PREFIX)
    ]
    assert [message["event"] for message in messages] == ["ready", "stopped"]
    ready = messages[0]["snapshot"]
    assert ready["state"] == "running"
    assert ready["config_path"] == str(config_dir / "config.yaml")
    assert urlparse(ready["web"]["origin"]).port not in {None, 0}
    assert urlparse(ready["onebot"]["endpoint"]).port not in {None, 0}
    assert ready["paths"]["local_root"] == str(tmp_path / "Local" / "QQDigest")
    assert "access_token" not in json.dumps(ready, ensure_ascii=False)


def test_from_paths_degrades_to_local_mode_when_qq_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qq_digest.desktop import setup as setup_module
    from qq_digest.desktop.paths import DesktopPaths

    paths = DesktopPaths.from_environment(
        {"APPDATA": str(tmp_path / "Roaming"), "LOCALAPPDATA": str(tmp_path / "Local")}
    )
    paths.ensure_directories()
    paths.config_file.write_text(
        "qq_uin: '123456789'\nonebot:\n  mode: reverse_ws\n", encoding="utf-8"
    )
    # Discovery reaches the registry and running processes, so a machine with QQ
    # installed would otherwise resolve a real path here.
    monkeypatch.setattr(setup_module, "discover_qq_installations", lambda _env: [])
    environment = {
        "APPDATA": str(tmp_path / "Roaming"),
        "LOCALAPPDATA": str(tmp_path / "Local"),
        "QQDIGEST_NAPCAT_ROOT": str(tmp_path / "napcat-shell"),
    }

    runtime = DesktopRuntime.from_paths(paths, environment=environment)

    assert runtime.napcat_supervisor is None
    snapshot = runtime.snapshot()
    assert snapshot["mode"] == "local"
    assert snapshot["napcat"]["state"] == "disabled"
    assert "QQ.exe" in snapshot["napcat"]["error"]

    # Retrying while the cause persists must refresh the reason rather than
    # raise: the protocol replaces action errors with a generic string.
    runtime._state = "running"
    retried = runtime.perform_action("retry_napcat")
    assert retried["mode"] == "local"
    assert "QQ.exe" in retried["napcat"]["error"]


def test_a_qq_build_the_patch_package_does_not_target_still_starts(
    tmp_path: Path,
) -> None:
    from qq_digest.desktop import napcat as napcat_module
    from qq_digest.desktop.paths import DesktopPaths

    paths = DesktopPaths.from_environment(
        {"APPDATA": str(tmp_path / "Roaming"), "LOCALAPPDATA": str(tmp_path / "Local")}
    )
    paths.ensure_directories()
    paths.config_file.write_text(
        "qq_uin: '123456789'\nonebot:\n  mode: reverse_ws\n", encoding="utf-8"
    )
    qq_executable = tmp_path / "QQNT" / "QQ.exe"
    qq_executable.parent.mkdir(parents=True)
    qq_executable.write_bytes(b"")
    hint = "内置 NapCat 的补丁包取自 QQ 9.9.22-40990，本机 QQ 是 9.9.31.49738，版本不一致可能是原因之一。"
    original = napcat_module.napcat_qq_version_hint

    # Upstream launcher.bat never compares versions, so a mismatch must still
    # produce a supervisor; the hint only decorates a later real failure.
    napcat_module.napcat_qq_version_hint = lambda *_a, **_k: hint
    try:
        runtime = DesktopRuntime.from_paths(
            paths,
            environment={
                "APPDATA": str(tmp_path / "Roaming"),
                "LOCALAPPDATA": str(tmp_path / "Local"),
                "QQDIGEST_NAPCAT_ROOT": str(tmp_path / "napcat-shell"),
                "QQDIGEST_QQ_EXECUTABLE": str(qq_executable),
            },
        )
    finally:
        napcat_module.napcat_qq_version_hint = original

    assert runtime.napcat_supervisor is not None
    assert runtime.snapshot()["mode"] == "napcat"
    assert runtime._napcat_version_hint == hint


def test_retry_leaves_local_mode_once_napcat_can_run(tmp_path: Path) -> None:
    class WorkingNapCat:
        def __init__(self) -> None:
            self.started: list[str] = []

        def start(self, endpoint: str) -> dict[str, Any]:
            self.started.append(endpoint)
            return self.snapshot()

        def snapshot(self) -> dict[str, Any]:
            return {
                "state": "qr_required",
                "ready": False,
                "online": False,
                "self_id": None,
            }

        def stop(self, timeout: float = 10.0) -> None:
            return None

    napcat = WorkingNapCat()
    resolutions: list[NapCatResolution] = [
        NapCatResolution(None, "未找到可用的 QQ.exe", None),
        NapCatResolution(napcat, None, None),
    ]
    runtime = DesktopRuntime(
        AppConfig(),
        config_path=tmp_path / "config.yaml",
        runner=FakeRunner(),
        scheduler=FakeScheduler(),
        onebot_service=FakeOneBotService(),
        napcat_unavailable="未找到可用的 QQ.exe",
        napcat_resolver=lambda: resolutions.pop(0),
        web_starter=lambda *args, **kwargs: FakeWebServer(),
    )
    runtime.start()

    blocked = runtime.perform_action("retry_napcat")
    assert blocked["mode"] == "local"
    assert "未找到可用的 QQ.exe" in blocked["napcat"]["error"]

    recovered = runtime.perform_action("retry_napcat")
    assert recovered["mode"] == "napcat"
    assert recovered["napcat"]["state"] == "qr_required"
    assert napcat.started == ["ws://127.0.0.1:43123/"]
    # The disabled placeholder must be gone, not merely cleared of its reason.
    assert runtime.snapshot()["napcat"] == napcat.snapshot()

    runtime.stop()


def test_retry_without_a_configured_napcat_still_refuses(tmp_path: Path) -> None:
    runtime = DesktopRuntime(
        AppConfig(),
        config_path=tmp_path / "config.yaml",
        runner=FakeRunner(),
        scheduler=FakeScheduler(),
        onebot_service=FakeOneBotService(),
        web_starter=lambda *args, **kwargs: FakeWebServer(),
    )
    runtime.start()

    with pytest.raises(DesktopRuntimeError, match="未启用 NapCat"):
        runtime.perform_action("retry_napcat")

    runtime.stop()


def test_start_degrades_to_local_mode_when_napcat_refuses_to_start(
    tmp_path: Path,
) -> None:
    class FailingNapCat:
        def __init__(self) -> None:
            self.stop_calls: list[float] = []

        def start(self, _endpoint: str) -> dict[str, Any]:
            raise RuntimeError("NapCat 启动失败")

        def snapshot(self) -> dict[str, Any]:
            return {"state": "error", "ready": False, "online": False}

        def stop(self, timeout: float = 10.0) -> None:
            self.stop_calls.append(timeout)

    napcat = FailingNapCat()
    onebot = FakeOneBotService()
    runtime = DesktopRuntime(
        AppConfig(),
        config_path=tmp_path / "config.yaml",
        runner=FakeRunner(),
        scheduler=FakeScheduler(),
        onebot_service=onebot,
        napcat_supervisor=napcat,
        web_starter=lambda *args, **kwargs: FakeWebServer(),
    )

    snapshot = runtime.start()

    # Web, scheduler, and OneBot must survive: the local decrypt-and-scan source
    # needs no NapCat, so exiting would strand the user for nothing.
    assert snapshot["state"] == "running"
    assert snapshot["ready"] is True
    assert snapshot["mode"] == "local"
    assert snapshot["web"]["ready"] is True
    assert snapshot["napcat"]["state"] == "disabled"
    assert "NapCat 启动失败" in snapshot["napcat"]["error"]
    assert onebot.started is True

    stopped = runtime.stop()
    assert stopped["state"] == "stopped"
    assert napcat.stop_calls == [10.0]
