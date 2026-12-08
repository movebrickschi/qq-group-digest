"""Owned NapCat process trees and desktop identity-readiness gating."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from qq_digest.config import AppConfig
from qq_digest.desktop.napcat import NapCatError, NapCatLaunchPlan
from qq_digest.desktop.napcat_supervisor import (
    NapCatProcessError,
    NapCatSupervisor,
    WindowsJobProcess,
)
from qq_digest.desktop.runtime import DesktopRuntime


class FakeWin32API:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.active = True

    def create_job(self) -> str:
        self.calls.append("create_job")
        return "job"

    def set_kill_on_close(self, job: str) -> None:
        self.calls.append(("kill_on_close", job))

    def create_suspended(
        self,
        executable: Path,
        argv: tuple[str, ...],
        cwd: Path,
        environment: dict[str, str],
    ) -> tuple[str, str, int]:
        self.calls.append(("create_suspended", executable, argv, cwd, environment))
        return "process", "thread", 4242

    def assign_process(self, job: str, process: str) -> None:
        self.calls.append(("assign", job, process))

    def resume_thread(self, thread: str) -> None:
        self.calls.append(("resume", thread))

    def is_process_active(self, process: str) -> bool:
        self.calls.append(("active", process))
        return self.active

    def terminate_job(self, job: str, exit_code: int) -> None:
        self.calls.append(("terminate", job, exit_code))
        self.active = False

    def wait_process(self, process: str, timeout: float) -> bool:
        self.calls.append(("wait", process, timeout))
        return True

    def close_handle(self, handle: str) -> None:
        self.calls.append(("close", handle))


def _release_tree(tmp_path: Path) -> tuple[Path, Path]:
    release = tmp_path / "release"
    release.mkdir()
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


def _plan(tmp_path: Path) -> NapCatLaunchPlan:
    release, qq = _release_tree(tmp_path)
    return NapCatLaunchPlan.create(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        webui_port=42123,
        webui_token="web-secret-abcdefghijklmnopqrstuvwxyz",
        uin="123456789",
    )


def test_launch_plan_hands_the_hook_its_patch_package_and_loader(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    release = tmp_path / "release"

    # NapCatWinBootHook.dll swaps QQ's resources\app\package.json for the patch
    # package and its entry point for the loader; without both, QQ boots as an
    # ordinary client and the WebUI never appears.
    assert plan.environment["NAPCAT_PATCH_PACKAGE"] == str(release / "qqnt.json")
    loader = Path(plan.environment["NAPCAT_LOAD_PATH"])
    assert loader == tmp_path / "state" / "loadNapCat.js"
    assert loader.is_file()
    assert (release / "napcat.mjs").as_uri() in loader.read_text(encoding="utf-8")
    # The install tree stays untouched: only work_dir is written.
    assert not (release / "loadNapCat.js").exists()


def test_launch_plan_refuses_a_release_without_the_patch_package(
    tmp_path: Path,
) -> None:
    release, qq = _release_tree(tmp_path)
    (release / "qqnt.json").unlink()

    with pytest.raises(NapCatError, match="缺少必要文件"):
        NapCatLaunchPlan.create(
            release_root=release,
            qq_executable=qq,
            work_dir=tmp_path / "state",
            webui_port=42123,
            webui_token="web-secret-abcdefghijklmnopqrstuvwxyz",
        )


def test_windows_job_process_assigns_before_resume_and_owns_exact_pid(
    tmp_path: Path,
) -> None:
    api = FakeWin32API()
    process = WindowsJobProcess(api=api)

    process.start(_plan(tmp_path))

    labels = [item if isinstance(item, str) else item[0] for item in api.calls]
    assert labels[:6] == [
        "create_job",
        "kill_on_close",
        "create_suspended",
        "assign",
        "resume",
        "close",
    ]
    snapshot = process.snapshot()
    assert snapshot == {"owned": True, "running": True, "pid": 4242, "exit_code": None}

    process.stop(timeout=2.5)
    labels = [item if isinstance(item, str) else item[0] for item in api.calls]
    assert "terminate" in labels
    assert ("wait", "process", 2.5) in api.calls
    assert api.calls[-2:] == [("close", "process"), ("close", "job")]
    assert process.snapshot() == {
        "owned": False,
        "running": False,
        "pid": None,
        "exit_code": None,
    }


class FakeOwnedProcess:
    def __init__(self) -> None:
        self.plan: NapCatLaunchPlan | None = None
        self.running = False
        self.stop_calls: list[float] = []

    def start(self, plan: NapCatLaunchPlan) -> None:
        self.plan = plan
        self.running = True

    def stop(self, timeout: float = 10.0) -> None:
        self.stop_calls.append(timeout)
        self.running = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "owned": self.plan is not None,
            "running": self.running,
            "pid": 5151 if self.plan else None,
            "exit_code": None,
        }


class FakeLoginWebUI:
    def request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        if path == "/api/QQLogin/CheckLoginStatus":
            return {"isLogin": True, "isOffline": False}
        if path == "/api/QQLogin/GetQQLoginInfo":
            return {
                "uin": "123456789",
                "nick": "Owned account",
                "online": True,
                "avatarUrl": "https://q1.qlogo.cn/g?b=qq&nk=123456789&s=100",
            }
        raise AssertionError((path, payload))

    def close(self) -> None:
        return None


def test_napcat_supervisor_writes_config_launches_owned_process_and_maps_login(
    tmp_path: Path,
) -> None:
    release, qq = _release_tree(tmp_path)
    owned = FakeOwnedProcess()
    supervisor = NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        process=owned,
        process_probe=lambda: [],
        port_factory=lambda: 42123,
        client_discover=lambda port, token: FakeLoginWebUI(),
        poll_interval=0.01,
    )

    started = supervisor.start("ws://127.0.0.1:43123/")
    assert started["process"]["owned"] is True
    deadline = time.monotonic() + 1.0
    snapshot = supervisor.snapshot()
    while not snapshot["online"] and time.monotonic() < deadline:
        time.sleep(0.01)
        snapshot = supervisor.snapshot()

    assert snapshot["state"] == "online"
    assert snapshot["online"] is True
    assert snapshot["self_id"] == "123456789"
    assert snapshot["process"] == {
        "owned": True,
        "running": True,
        "pid": 5151,
        "exit_code": None,
    }
    assert owned.plan is not None
    assert owned.plan.executable == release / "NapCatWinBootMain.exe"
    onebot = json.loads((tmp_path / "state" / "config" / "onebot11.json").read_text())
    assert onebot["network"]["websocketClients"][0]["url"] == "ws://127.0.0.1:43123/"
    assert "web-secret" not in json.dumps(snapshot)
    assert "onebot-secret" not in json.dumps(snapshot)

    supervisor.stop(timeout=2.0)
    assert owned.stop_calls == [2.0]
    assert supervisor.snapshot()["state"] == "stopped"


def test_napcat_supervisor_starts_beside_an_already_running_qq(
    tmp_path: Path,
) -> None:
    # The injected QQ replaces QQ's entry point, so it never reaches the
    # single-instance handshake an ordinary client performs.  One account can
    # therefore stay logged in normally while another is driven through NapCat.
    release, qq = _release_tree(tmp_path)
    owned = FakeOwnedProcess()
    probes: list[str] = []

    def probe() -> list[int]:
        probes.append("probe")
        return [100, 200]

    supervisor = NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        process=owned,
        process_probe=probe,
        port_factory=lambda: 42123,
        client_discover=lambda port, token: FakeLoginWebUI(),
    )

    supervisor.start("ws://127.0.0.1:43123/")

    deadline = time.monotonic() + 1.0
    snapshot = supervisor.snapshot()
    while not snapshot["online"] and time.monotonic() < deadline:
        time.sleep(0.01)
        snapshot = supervisor.snapshot()

    assert snapshot["online"] is True
    assert snapshot["self_id"] == "123456789"
    assert owned.plan is not None
    # Foreign QQ processes are never inspected on the way in, and only the job
    # object's own tree is stopped, so the user's other client is untouched.
    assert probes == []

    supervisor.stop(timeout=2.0)
    assert owned.stop_calls == [2.0]


class FakeRunner:
    def snapshot(self) -> dict[str, Any]:
        return {"job": {"state": "idle"}}

    def wait_idle(self, _timeout: float | None = None) -> bool:
        return True


class FakeScheduler:
    def start(self) -> None:
        return None

    def shutdown(self, wait: bool = True) -> None:
        return None

    def snapshot(self) -> dict[str, Any]:
        return {"running": False}


class MutableOneBot:
    def __init__(self) -> None:
        self.connected = False
        self.self_id: str | None = None

    def start(self, timeout: float = 10.0) -> None:
        return None

    def stop(self, timeout: float = 10.0) -> None:
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": "connected" if self.connected else "listening",
            "ready": True,
            "connected": self.connected,
            "mode": "reverse_ws",
            "endpoint": "ws://127.0.0.1:43123/",
            "self_id": self.self_id,
            "error": None,
            "received": 0,
            "stored": 0,
            "skipped": 0,
        }


class MutableNapCat:
    def __init__(self) -> None:
        self.online = False
        self.self_id: str | None = None
        self.start_calls: list[str] = []
        self.stop_calls: list[float] = []

    def start(self, endpoint: str) -> dict[str, Any]:
        self.start_calls.append(endpoint)
        return self.snapshot()

    def stop(self, timeout: float = 10.0) -> None:
        self.stop_calls.append(timeout)

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": "online" if self.online else "qr_required",
            "ready": self.online,
            "online": self.online,
            "offline": False,
            "self_id": self.self_id,
            "nickname": None,
            "avatar_url": None,
            "qr_code": None,
            "error": None,
            "process": {"owned": True, "running": True, "pid": 5151, "exit_code": None},
        }


class FakeServer:
    origin = "http://127.0.0.1:45123"
    bootstrap_url = "http://127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH"

    def shutdown(self) -> None:
        return None

    def server_close(self) -> None:
        return None


def test_desktop_runtime_requires_matching_napcat_and_onebot_identity(
    tmp_path: Path,
) -> None:
    cfg = AppConfig(qq_uin="123456789")
    cfg.onebot.mode = "reverse_ws"
    config_path = tmp_path / "config.yaml"
    config_path.write_text("qq_uin: '123456789'\n")
    onebot = MutableOneBot()
    napcat = MutableNapCat()
    runtime = DesktopRuntime(
        cfg,
        config_path=config_path,
        runner=FakeRunner(),
        scheduler=FakeScheduler(),
        onebot_service=onebot,
        napcat_supervisor=napcat,
        web_starter=lambda *_args, **_kwargs: FakeServer(),
    )

    waiting = runtime.start()
    assert napcat.start_calls == ["ws://127.0.0.1:43123/"]
    assert waiting["state"] == "qr_required"
    assert waiting["ready"] is False
    assert waiting["web"]["ready"] is True

    napcat.online = True
    napcat.self_id = "123456789"
    onebot.connected = True
    onebot.self_id = "987654321"
    mismatch = runtime.snapshot()
    assert mismatch["state"] == "identity_mismatch"
    assert mismatch["ready"] is False

    onebot.self_id = "123456789"
    ready = runtime.snapshot()
    assert ready["state"] == "running"
    assert ready["ready"] is True

    runtime.stop()
    assert napcat.stop_calls == [10.0]


class SequencedOwnedProcess(FakeOwnedProcess):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events
        self.plans: list[NapCatLaunchPlan] = []

    def start(self, plan: NapCatLaunchPlan) -> None:
        self.events.append("start")
        self.plans.append(plan)
        super().start(plan)

    def stop(self, timeout: float = 10.0) -> None:
        self.events.append("stop")
        super().stop(timeout)


class RefreshingLoginWebUI:
    def __init__(self) -> None:
        self.refreshes = 0

    def request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        if path == "/api/QQLogin/CheckLoginStatus":
            return {"isLogin": False, "isOffline": False}
        if path in {
            "/api/QQLogin/GetQuickLoginListNew",
            "/api/QQLogin/GetQuickLoginList",
        }:
            return []
        if path == "/api/QQLogin/RefreshQRcode":
            self.refreshes += 1
            return {}
        if path == "/api/QQLogin/GetQQLoginQrcode":
            return {
                "qrcode": f"https://ssl.ptlogin2.qq.com/ptqrshow?k=safe-{self.refreshes}"
            }
        raise AssertionError((path, payload))

    def close(self) -> None:
        return None


def _wait_for(supervisor: NapCatSupervisor, predicate: Any) -> dict[str, Any]:
    deadline = time.monotonic() + 2.0
    snapshot = supervisor.snapshot()
    while not predicate(snapshot) and time.monotonic() < deadline:
        time.sleep(0.01)
        snapshot = supervisor.snapshot()
    return snapshot


def test_napcat_webui_discovery_retries_without_duplicate_process(
    tmp_path: Path,
) -> None:
    from qq_digest.desktop.diagnostics import RetryPolicy
    from qq_digest.desktop.napcat import NapCatAPIError

    release, qq = _release_tree(tmp_path)
    events: list[str] = []
    owned = SequencedOwnedProcess(events)
    discoveries = 0

    def discover(_port: int, _token: str) -> FakeLoginWebUI:
        nonlocal discoveries
        discoveries += 1
        if discoveries < 3:
            raise NapCatAPIError("NapCat WebUI 暂时不可用")
        return FakeLoginWebUI()

    supervisor = NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        process=owned,
        process_probe=lambda: [],
        port_factory=lambda: 42123,
        client_discover=discover,
        poll_interval=0.01,
        discovery_policy=RetryPolicy(
            max_attempts=4,
            initial_delay=0,
            multiplier=1,
            max_delay=0,
            timeout=1,
        ),
    )

    supervisor.start("ws://127.0.0.1:43123/")
    snapshot = _wait_for(supervisor, lambda value: value["online"])

    assert snapshot["state"] == "online"
    assert discoveries == 3
    assert events == ["start"]
    supervisor.stop()


def test_napcat_owned_process_crash_releases_job_rotates_secret_and_restarts(
    tmp_path: Path,
) -> None:
    from qq_digest.desktop.diagnostics import RetryPolicy

    release, qq = _release_tree(tmp_path)
    events: list[str] = []
    owned = SequencedOwnedProcess(events)
    ports = iter([42123, 42124, 42125])
    discovered: list[tuple[int, str]] = []

    def discover(port: int, token: str) -> FakeLoginWebUI:
        discovered.append((port, token))
        return FakeLoginWebUI()

    supervisor = NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        process=owned,
        process_probe=lambda: [],
        port_factory=lambda: next(ports),
        client_discover=discover,
        poll_interval=0.01,
        discovery_policy=RetryPolicy(
            max_attempts=2,
            initial_delay=0,
            multiplier=1,
            max_delay=0,
            timeout=1,
        ),
        max_process_restarts=2,
    )

    supervisor.start("ws://127.0.0.1:43123/")
    assert _wait_for(supervisor, lambda value: value["online"])["online"] is True
    owned.running = False
    restarted = _wait_for(supervisor, lambda _value: len(owned.plans) >= 2)
    restarted = _wait_for(supervisor, lambda value: value["online"])

    assert restarted["online"] is True
    assert events[:3] == ["start", "stop", "start"]
    assert len(discovered) >= 2
    assert discovered[0][0] != discovered[1][0]
    assert discovered[0][1] != discovered[1][1]
    assert (
        owned.plans[0].environment["NAPCAT_WEBUI_SECRET_KEY"]
        != owned.plans[1].environment["NAPCAT_WEBUI_SECRET_KEY"]
    )
    supervisor.stop()


def test_napcat_process_restart_budget_is_finite(tmp_path: Path) -> None:
    from qq_digest.desktop.diagnostics import RetryPolicy

    class ExitingProcess(SequencedOwnedProcess):
        def snapshot(self) -> dict[str, Any]:
            return {
                "owned": self.plan is not None,
                "running": False,
                "pid": 5151 if self.plan else None,
                "exit_code": 1,
            }

    release, qq = _release_tree(tmp_path)
    events: list[str] = []
    owned = ExitingProcess(events)
    next_port = iter(range(42123, 42130)).__next__
    supervisor = NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        process=owned,
        process_probe=lambda: [],
        port_factory=next_port,
        client_discover=lambda _port, _token: FakeLoginWebUI(),
        poll_interval=0.01,
        discovery_policy=RetryPolicy(
            max_attempts=2,
            initial_delay=0,
            multiplier=1,
            max_delay=0,
            timeout=1,
        ),
        max_process_restarts=2,
    )

    supervisor.start("ws://127.0.0.1:43123/")
    snapshot = _wait_for(supervisor, lambda value: value["state"] == "error")

    assert snapshot["state"] == "error"
    assert snapshot["error"] == "NapCat 进程反复退出"
    assert len(owned.plans) == 3
    assert events[:5] == ["start", "stop", "start", "stop", "start"]
    supervisor.stop()


def test_napcat_manual_retry_and_qr_refresh_do_not_restart_live_process(
    tmp_path: Path,
) -> None:
    from qq_digest.desktop.diagnostics import RetryPolicy
    from qq_digest.desktop.napcat import NapCatAPIError

    release, qq = _release_tree(tmp_path)
    events: list[str] = []
    owned = SequencedOwnedProcess(events)
    available = False
    webui = RefreshingLoginWebUI()

    def discover(_port: int, _token: str) -> RefreshingLoginWebUI:
        if not available:
            raise NapCatAPIError("NapCat WebUI 暂时不可用")
        return webui

    supervisor = NapCatSupervisor(
        release_root=release,
        qq_executable=qq,
        work_dir=tmp_path / "state",
        target_uin="123456789",
        onebot_token="onebot-secret-abcdefghijklmnopqrstuvwxyz",
        process=owned,
        process_probe=lambda: [],
        port_factory=lambda: 42123,
        client_discover=discover,
        poll_interval=0.05,
        discovery_policy=RetryPolicy(
            max_attempts=2,
            initial_delay=0,
            multiplier=1,
            max_delay=0,
            timeout=1,
        ),
    )

    supervisor.start("ws://127.0.0.1:43123/")
    assert _wait_for(supervisor, lambda value: value["state"] == "error")["state"] == "error"
    available = True
    supervisor.retry()
    first = _wait_for(supervisor, lambda value: value["state"] == "qr_required")
    assert first["qr_code"].endswith("safe-1")

    refreshed = supervisor.refresh_qr()
    assert refreshed["state"] == "qr_required"
    assert refreshed["qr_code"].endswith("safe-2")
    assert events == ["start"]
    supervisor.stop()


def _windows_pid_active(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object E2E")
def test_real_windows_job_kills_only_owned_parent_and_descendant(
    tmp_path: Path,
) -> None:
    helper = tmp_path / "job_helper.py"
    pid_file = tmp_path / "pids.json"
    helper.write_text(
        "import json, os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
        "    json.dump({'parent': os.getpid(), 'child': child.pid}, handle)\n"
        "    handle.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    sentinel = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    owned = WindowsJobProcess()
    try:
        plan = SimpleNamespace(
            executable=Path(sys.executable),
            argv=(str(helper), str(pid_file)),
            cwd=tmp_path,
            environment={},
        )
        owned.start(plan)
        deadline = time.monotonic() + 10
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.is_file()
        pids = json.loads(pid_file.read_text(encoding="utf-8"))
        assert owned.snapshot()["pid"] == pids["parent"]
        assert _windows_pid_active(pids["parent"])
        assert _windows_pid_active(pids["child"])
        assert _windows_pid_active(sentinel.pid)

        owned.stop(timeout=5)
        deadline = time.monotonic() + 5
        while (
            _windows_pid_active(pids["parent"])
            or _windows_pid_active(pids["child"])
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _windows_pid_active(pids["parent"])
        assert not _windows_pid_active(pids["child"])
        assert _windows_pid_active(sentinel.pid)
    finally:
        try:
            owned.stop(timeout=1)
        except NapCatProcessError:
            pass
        if sentinel.poll() is None:
            sentinel.terminate()
            try:
                sentinel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sentinel.kill()
                sentinel.wait(timeout=5)
