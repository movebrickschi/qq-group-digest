"""Safe desktop shutdown, credential neutralization, and normal QQ restore."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping

import pytest

from qq_digest.config import AppConfig
from qq_digest.desktop.napcat import NapCatLaunchPlan
from qq_digest.desktop.napcat_supervisor import NapCatProcessError, NapCatSupervisor
from qq_digest.desktop.runtime import DesktopRuntime


ONEBOT_SECRET = "onebot-secret-abcdefghijklmnopqrstuvwxyz"


def _release_tree(tmp_path: Path) -> tuple[Path, Path]:
    release = tmp_path / "release"
    release.mkdir(parents=True)
    for name in (
        "NapCatWinBootMain.exe",
        "NapCatWinBootHook.dll",
        "napcat.mjs",
        "qqnt.json",
    ):
        (release / name).write_bytes(b"fixture")
    qq = tmp_path / "QQ" / "QQ.exe"
    qq.parent.mkdir()
    qq.write_bytes(b"fixture")
    return release, qq


class OwnedProcess:
    def __init__(self, events: list[str], *, fail_start: bool = False, fail_stop: bool = False) -> None:
        self.events = events
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.plan: NapCatLaunchPlan | None = None
        self.running = False

    def start(self, plan: NapCatLaunchPlan) -> None:
        self.events.append("job:start")
        self.plan = plan
        if self.fail_start:
            raise OSError("start failed token=start-canary")
        self.running = True

    def stop(self, timeout: float = 10.0) -> None:
        self.events.append("job:stop")
        if self.fail_stop:
            raise OSError("stop failed token=stop-canary")
        self.running = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "owned": self.plan is not None,
            "running": self.running,
            "pid": 5151 if self.plan else None,
            "exit_code": None,
        }


class LoginWebUI:
    def request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        if path == "/api/QQLogin/CheckLoginStatus":
            return {"isLogin": True, "isOffline": False}
        if path == "/api/QQLogin/GetQQLoginInfo":
            return {
                "uin": "123456789",
                "nick": "Owned",
                "online": True,
                "avatarUrl": None,
            }
        raise AssertionError((path, payload))

    def close(self) -> None:
        return None


def _supervisor(
    tmp_path: Path,
    owned: OwnedProcess,
    *,
    process_probe: Any = lambda: [],
    normal_launcher: Any = None,
) -> NapCatSupervisor:
    release, qq = _release_tree(tmp_path)
    return NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token=ONEBOT_SECRET,
        process=owned,
        process_probe=process_probe,
        port_factory=lambda: 42123,
        client_discover=lambda _port, _token: LoginWebUI(),
        poll_interval=0.01,
        base_environment={
            "PATH": "C:\\Windows\\System32",
            "SAFE_VALUE": "keep-me",
            "NAPCAT_WORKDIR": "C:\\secret-workdir",
            "NAPCAT_WEBUI_SECRET_KEY": "env-canary",
            "QQDIGEST_NAPCAT_ROOT": "C:\\secret-release",
            "QQDIGEST_QQ_EXECUTABLE": "C:\\secret-qq",
            "NODE_OPTIONS": "--require malicious.js",
            "ELECTRON_RUN_AS_NODE": "1",
        },
        normal_qq_launcher=normal_launcher,
    )


def _all_config_text(work_dir: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((work_dir / "config").glob("*.json"))
    )


def test_shutdown_neutralizes_tokens_then_restores_normal_qq_once(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    owned = OwnedProcess(events)
    launches: list[tuple[Path, dict[str, str]]] = []

    def launch(executable: Path, environment: Mapping[str, str]) -> int:
        events.append("qq:normal")
        launches.append((executable, dict(environment)))
        return 6262

    supervisor = _supervisor(tmp_path, owned, normal_launcher=launch)
    supervisor.start("ws://127.0.0.1:43123/")
    deadline = time.monotonic() + 1
    while not supervisor.snapshot()["online"] and time.monotonic() < deadline:
        time.sleep(0.01)

    before = _all_config_text(tmp_path / "state")
    assert ONEBOT_SECRET in before
    assert "NAPCAT_WEBUI_SECRET_KEY" in owned.plan.environment

    supervisor.stop(timeout=2.0)
    assert events == ["job:start", "job:stop"]
    neutralized = _all_config_text(tmp_path / "state")
    assert ONEBOT_SECRET not in neutralized
    assert owned.plan.environment["NAPCAT_WEBUI_SECRET_KEY"] not in neutralized
    webui = json.loads((tmp_path / "state" / "config" / "webui.json").read_text())
    onebot = json.loads((tmp_path / "state" / "config" / "onebot11.json").read_text())
    assert webui["disableWebUI"] is True
    assert webui["token"] == ""
    assert onebot["network"]["websocketClients"] == []

    assert supervisor.restore_normal_qq() is True
    assert supervisor.restore_normal_qq() is True
    assert events == ["job:start", "job:stop", "qq:normal"]
    assert len(launches) == 1
    executable, environment = launches[0]
    assert executable.name == "QQ.exe"
    assert environment["SAFE_VALUE"] == "keep-me"
    assert all(not key.upper().startswith("NAPCAT_") for key in environment)
    assert "QQDIGEST_NAPCAT_ROOT" not in environment
    assert "QQDIGEST_QQ_EXECUTABLE" not in environment
    assert "NODE_OPTIONS" not in environment
    assert "ELECTRON_RUN_AS_NODE" not in environment


def test_shutdown_never_restores_when_job_cleanup_fails_or_external_qq_exists(
    tmp_path: Path,
) -> None:
    failed_events: list[str] = []
    failed_launches: list[str] = []
    failed = _supervisor(
        tmp_path / "failed",
        OwnedProcess(failed_events, fail_stop=True),
        normal_launcher=lambda _exe, _env: failed_launches.append("launched"),
    )
    failed.start("ws://127.0.0.1:43123/")
    with pytest.raises(NapCatProcessError, match="停止 NapCat"):
        failed.stop()
    assert failed.restore_normal_qq() is False
    assert failed_launches == []

    external_root = tmp_path / "external"
    external_launches: list[str] = []
    external = _supervisor(
        external_root,
        OwnedProcess([]),
        # The user's other QQ stays logged in for the whole session; restoring an
        # ordinary client on top of it would hand them a duplicate window.
        process_probe=lambda: [9001],
        normal_launcher=lambda _exe, _env: external_launches.append("launched"),
    )
    external.start("ws://127.0.0.1:43123/")
    external.stop()
    assert external.restore_normal_qq() is False
    assert external.restore_normal_qq() is False
    assert external_launches == []


def test_failed_injected_launch_neutralizes_written_credentials(
    tmp_path: Path,
) -> None:
    owned = OwnedProcess([], fail_start=True)
    supervisor = _supervisor(tmp_path, owned, normal_launcher=lambda _exe, _env: 1)

    with pytest.raises(NapCatProcessError, match="NapCat 启动失败"):
        supervisor.start("ws://127.0.0.1:43123/")

    configs = _all_config_text(tmp_path / "state")
    assert ONEBOT_SECRET not in configs
    assert "env-canary" not in configs
    assert supervisor.restore_normal_qq() is False


def test_desktop_runtime_restores_normal_qq_after_every_service_is_stopped(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    class Runner:
        def snapshot(self) -> dict[str, Any]:
            return {}

        def wait_idle(self, _timeout: float | None = None) -> bool:
            events.append("jobs:idle")
            return True

    class Scheduler:
        def start(self) -> None:
            events.append("scheduler:start")

        def shutdown(self, wait: bool = True) -> None:
            events.append("scheduler:stop")

        def snapshot(self) -> dict[str, Any]:
            return {}

    class OneBot:
        def start(self, timeout: float = 10.0) -> None:
            events.append("onebot:start")

        def stop(self, timeout: float = 10.0) -> None:
            events.append("onebot:stop")

        def snapshot(self) -> dict[str, Any]:
            return {
                "state": "listening",
                "ready": True,
                "connected": False,
                "endpoint": "ws://127.0.0.1:43123/",
            }

    class NapCat:
        def start(self, _endpoint: str) -> dict[str, Any]:
            events.append("napcat:start")
            return self.snapshot()

        def stop(self, timeout: float = 10.0) -> None:
            events.append("napcat:stop")

        def restore_normal_qq(self) -> bool:
            events.append("qq:restore")
            return True

        def snapshot(self) -> dict[str, Any]:
            return {
                "state": "qr_required",
                "online": False,
                "offline": False,
                "error": None,
                "process": {"owned": True, "running": True},
            }

    class Server:
        origin = "http://127.0.0.1:45123"
        bootstrap_url = "http://127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH"

        def shutdown(self) -> None:
            events.append("web:stop")

        def server_close(self) -> None:
            events.append("web:close")

    cfg = AppConfig(qq_uin="123456789")
    cfg.onebot.mode = "reverse_ws"
    config_path = tmp_path / "config.yaml"
    config_path.write_text("qq_uin: '123456789'\n", encoding="utf-8")
    runtime = DesktopRuntime(
        cfg,
        config_path=config_path,
        runner=Runner(),
        scheduler=Scheduler(),
        onebot_service=OneBot(),
        napcat_supervisor=NapCat(),
        web_starter=lambda *_args, **_kwargs: Server(),
    )

    runtime.start()
    runtime.stop()

    shutdown = events[events.index("scheduler:stop") :]
    assert shutdown == [
        "scheduler:stop",
        "napcat:stop",
        "web:stop",
        "web:close",
        "jobs:idle",
        "onebot:stop",
        "qq:restore",
    ]
