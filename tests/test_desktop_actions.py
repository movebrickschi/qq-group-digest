"""Strict desktop runtime recovery action protocol."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from qq_digest.desktop.runtime import (
    RUNTIME_MESSAGE_PREFIX,
    DesktopRuntimeError,
    serve_runtime_protocol,
)


class ActionRuntime:
    def __init__(self) -> None:
        self.actions: list[str] = []
        self.state = "running"

    def start(self) -> dict[str, Any]:
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return {"state": self.state, "ready": self.state == "running"}

    def perform_action(self, action: str) -> dict[str, Any]:
        self.actions.append(action)
        if action == "restart_napcat":
            self.state = "waiting_webui"
        return self.snapshot()

    def stop(self) -> dict[str, Any]:
        self.state = "stopped"
        return self.snapshot()


def _messages(output: io.StringIO) -> list[dict[str, Any]]:
    return [
        json.loads(line.removeprefix(RUNTIME_MESSAGE_PREFIX))
        for line in output.getvalue().splitlines()
        if line.startswith(RUNTIME_MESSAGE_PREFIX)
    ]


def test_runtime_protocol_accepts_only_exact_allowlisted_action_schema() -> None:
    runtime = ActionRuntime()
    source = io.StringIO(
        '{"command":"action","action":"retry_napcat"}\n'
        '{"command":"action","action":"refresh_qr","path":"C:/bad"}\n'
        '{"command":"action","action":"run_executable"}\n'
        '{"command":"snapshot","token":"token-canary"}\n'
        '{"command":"shutdown"}\n'
    )
    output = io.StringIO()

    assert serve_runtime_protocol(runtime, input_stream=source, output_stream=output) == 0

    messages = _messages(output)
    assert [message["event"] for message in messages] == [
        "ready",
        "snapshot",
        "error",
        "error",
        "error",
        "stopped",
    ]
    assert runtime.actions == ["retry_napcat"]
    assert all("token-canary" not in json.dumps(message) for message in messages)


def test_desktop_runtime_action_allowlist_and_dispatch() -> None:
    class NapCat:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        def retry(self) -> dict[str, Any]:
            self.calls.append("retry")
            return {}

        def refresh_qr(self) -> dict[str, Any]:
            self.calls.append("refresh")
            return {}

        def restart(self, endpoint: str) -> dict[str, Any]:
            self.calls.append(("restart", endpoint))
            return {}

        def snapshot(self) -> dict[str, Any]:
            return {
                "state": "qr_required",
                "online": False,
                "offline": False,
                "error": None,
                "process": {"owned": True, "running": True},
            }

    class OneBot:
        def snapshot(self) -> dict[str, Any]:
            return {
                "state": "listening",
                "ready": True,
                "connected": False,
                "endpoint": "ws://127.0.0.1:43123/",
            }

    class Static:
        def snapshot(self) -> dict[str, Any]:
            return {}

    # Build without starting components; action dispatch itself is the target.
    from qq_digest.config import AppConfig
    from qq_digest.desktop.runtime import DesktopRuntime

    cfg = AppConfig(qq_uin="123456789")
    napcat = NapCat()
    runtime = DesktopRuntime(
        cfg,
        config_path="config.yaml",
        runner=Static(),
        scheduler=Static(),
        onebot_service=OneBot(),
        napcat_supervisor=napcat,
    )
    runtime._state = "running"

    runtime.perform_action("retry_napcat")
    runtime.perform_action("refresh_qr")
    runtime.perform_action("restart_napcat")

    assert napcat.calls == [
        "retry",
        "refresh",
        ("restart", "ws://127.0.0.1:43123/"),
    ]
    with pytest.raises(DesktopRuntimeError, match="不支持"):
        runtime.perform_action("run_executable")
