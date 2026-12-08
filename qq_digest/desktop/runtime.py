"""Unified Python sidecar runtime for the Electron desktop application."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, TextIO

from ..config import AppConfig, load_config
from ..jobs import JobRunner
from ..onebot.service import OneBotService
from ..schedule import DigestScheduler, load_schedule_from_app
from ..web import start_web_server
from .diagnostics import safe_error_message
from .paths import DesktopPaths

RUNTIME_PROTOCOL_VERSION = 1
RUNTIME_MESSAGE_PREFIX = "QQDIGEST_RUNTIME "
RUNTIME_ACTIONS = frozenset(
    {"retry_napcat", "refresh_qr", "restart_napcat"}
)


class DesktopRuntimeError(RuntimeError):
    """The desktop sidecar failed to establish or stop its service graph."""


class NapCatResolution(NamedTuple):
    """Either an owned supervisor, or why this machine cannot have one."""

    supervisor: Any | None
    unavailable: str | None
    version_hint: str | None


def _resolve_napcat_supervisor(
    cfg: AppConfig,
    paths: DesktopPaths,
    environment: Mapping[str, str],
    release_root: str,
) -> NapCatResolution:
    """Build an owned NapCat supervisor, or explain why this machine cannot."""
    from .napcat import generate_napcat_secret, napcat_qq_version_hint
    from .napcat_supervisor import NapCatSupervisor
    from .setup import discover_qq_installations

    if cfg.onebot.mode != "reverse_ws":
        return NapCatResolution(None, "桌面 NapCat 集成要求 onebot.mode=reverse_ws", None)
    if len(cfg.onebot.access_token) < 24:
        cfg.onebot.access_token = generate_napcat_secret()
    explicit_qq = environment.get("QQDIGEST_QQ_EXECUTABLE")
    installations = (
        [Path(explicit_qq)]
        if explicit_qq
        else discover_qq_installations(environment)
    )
    if not installations:
        return NapCatResolution(None, "未找到可用的 QQ.exe", None)
    # Only a hint: upstream launcher.bat boots whatever QQ the registry points at
    # without comparing versions, so a mismatch must not block the attempt.
    hint = napcat_qq_version_hint(Path(release_root), installations[0])
    return NapCatResolution(
        NapCatSupervisor(
            release_root=Path(release_root),
            qq_executable=installations[0],
            work_dir=paths.napcat_dir,
            target_uin=cfg.qq_uin,
            onebot_token=cfg.onebot.access_token,
            base_environment=environment,
        ),
        None,
        hint,
    )


class DesktopRuntime:
    """Own Web, scheduler, OneBot, and an optional owned NapCat session."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        config_path: Path,
        paths: DesktopPaths | None = None,
        runner: Any | None = None,
        scheduler: Any | None = None,
        onebot_service: Any | None = None,
        napcat_supervisor: Any | None = None,
        napcat_unavailable: str | None = None,
        napcat_version_hint: str | None = None,
        napcat_resolver: Callable[[], NapCatResolution] | None = None,
        web_starter: Callable[..., Any] = start_web_server,
    ) -> None:
        self.cfg = cfg
        self.config_path = Path(config_path)
        self.paths = paths
        self.runner = runner if runner is not None else JobRunner(cfg)

        if scheduler is None:
            schedule, errors = load_schedule_from_app(cfg)
            scheduler = DigestScheduler(
                schedule,
                fire=lambda source: self.runner.run_blocking(source=source),
                errors=errors,
            )
        self.scheduler = scheduler

        # Desktop endpoints are private and ephemeral. NapCat is configured only
        # after OneBot has published its actual reverse-WebSocket endpoint.
        self.cfg.web.host = "127.0.0.1"
        self.cfg.web.port = 0
        self.cfg.onebot.host = "127.0.0.1"
        if self.cfg.onebot.mode == "reverse_ws":
            self.cfg.onebot.port = 0
        if self.cfg.onebot.enable_http_webhook:
            self.cfg.onebot.http_port = 0

        self.onebot_service = (
            onebot_service
            if onebot_service is not None
            else OneBotService(self.cfg)
        )
        self.napcat_supervisor = napcat_supervisor
        # A reason means the console runs in local mode: no owned QQ session, so
        # only the local decrypt-and-scan source is available.
        self._napcat_unavailable: str | None = (
            safe_error_message(napcat_unavailable, fallback="NapCat 未启用")
            if napcat_unavailable
            else None
        )
        self._napcat_version_hint = napcat_version_hint
        # Re-runs the whole NapCat precondition check, so a retry picks up a QQ
        # that was closed, installed, or upgraded since the sidecar started.
        self._napcat_resolver = napcat_resolver
        self._web_starter = web_starter
        self._web_server: Any | None = None

        self._lock = threading.RLock()
        self._action_lock = threading.Lock()
        self._state = "created"
        self._error: str | None = None
        self._onebot_started = False
        self._napcat_started = False
        self._scheduler_started = False

    @classmethod
    def from_paths(
        cls,
        paths: DesktopPaths,
        *,
        environment: Mapping[str, str] | None = None,
    ) -> "DesktopRuntime":
        """Load AppData config and enable NapCat when its release is supplied."""
        paths.ensure_directories()
        if not paths.config_file.is_file():
            raise DesktopRuntimeError(
                f"桌面配置不存在：{paths.config_file}"
            )
        cfg = load_config(paths.config_file, path_base=paths.local_root)
        env = os.environ if environment is None else environment
        napcat_supervisor = None
        napcat_unavailable = None
        napcat_version_hint = None
        resolver: Callable[[], NapCatResolution] | None = None
        release_value = env.get("QQDIGEST_NAPCAT_ROOT")
        if release_value:
            def resolver() -> NapCatResolution:
                return _resolve_napcat_supervisor(cfg, paths, env, release_value)

            napcat_supervisor, napcat_unavailable, napcat_version_hint = resolver()
        return cls(
            cfg,
            config_path=paths.config_file,
            paths=paths,
            napcat_supervisor=napcat_supervisor,
            napcat_unavailable=napcat_unavailable,
            napcat_version_hint=napcat_version_hint,
            napcat_resolver=resolver,
        )

    def start(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Start every component or roll back all components already started."""
        with self._lock:
            if self._state == "running":
                return self.snapshot()
            if self._state != "created":
                raise DesktopRuntimeError(
                    f"desktop-runtime 当前状态不能启动：{self._state}"
                )
            self._state = "starting"
            self._error = None

        try:
            self._onebot_started = True
            self.onebot_service.start(timeout=timeout)

            self._scheduler_started = True
            self.scheduler.start()

            self._web_server = self._web_starter(
                self.cfg,
                open_browser=False,
                background=True,
                runner=self.runner,
                scheduler=self.scheduler,
                config_path=self.config_path,
                announce_url=False,
            )

            self._start_napcat_or_degrade()
        except Exception as exc:  # noqa: BLE001 - lifecycle rollback boundary
            cleanup_errors = self._shutdown_components(
                timeout=timeout, wait_for_job=False
            )
            detail = safe_error_message(
                exc,
                fallback="组件启动失败",
            )
            if cleanup_errors:
                detail = f"{detail}；回滚失败：{'；'.join(cleanup_errors)}"
            with self._lock:
                self._state = "error"
                self._error = detail
            raise DesktopRuntimeError(
                f"desktop-runtime 启动失败：{detail}"
            ) from exc

        with self._lock:
            self._state = "running"
        return self.snapshot()

    def _leave_local_mode(self) -> dict[str, Any]:
        """Rebuild and start NapCat in place, so recovery needs no app restart.

        A still-blocked retry is a state, not a failure: the refreshed reason
        goes back in the snapshot instead of the protocol's generic action error,
        which would otherwise hide why the retry did not take.
        """
        resolver = self._napcat_resolver
        if resolver is None:
            raise DesktopRuntimeError("当前 runtime 未启用 NapCat")
        previous = self.napcat_supervisor
        if previous is not None and self._napcat_started:
            try:
                previous.stop(timeout=5.0)
            except Exception:  # noqa: BLE001 - best-effort replacement
                pass
            self._napcat_started = False
        try:
            supervisor, reason, hint = resolver()
        except Exception as exc:  # noqa: BLE001 - precondition probe boundary
            supervisor, reason, hint = (
                None,
                safe_error_message(exc, fallback="NapCat 检测失败"),
                None,
            )
        if supervisor is None:
            with self._lock:
                self._napcat_version_hint = hint
                self._napcat_unavailable = safe_error_message(
                    reason, fallback="NapCat 未启用"
                )
            return self.snapshot()
        with self._lock:
            self.napcat_supervisor = supervisor
            self._napcat_version_hint = hint
            self._napcat_unavailable = None
        self._start_napcat_or_degrade()
        return self.snapshot()

    def _start_napcat_or_degrade(self) -> None:
        """Degrade to local mode instead of failing the whole service graph.

        Without NapCat the console loses live OneBot ingestion, but the local
        decrypt-and-scan source needs no protocol client at all, so keeping Web,
        scheduler, and OneBot alive beats exiting. The supervisor stays attached
        so shutdown still stops it and restores ordinary QQ.
        """
        supervisor = self.napcat_supervisor
        if supervisor is None or self._napcat_unavailable is not None:
            return
        try:
            endpoint = self.onebot_service.snapshot().get("endpoint")
            if not isinstance(endpoint, str) or not endpoint:
                raise DesktopRuntimeError("OneBot 未发布反向 WebSocket 地址")
            self._napcat_started = True
            supervisor.start(endpoint)
        except Exception as exc:  # noqa: BLE001 - degradation boundary
            reason = safe_error_message(exc, fallback="NapCat 启动失败")
            with self._lock:
                if self._napcat_version_hint:
                    reason = f"{reason} {self._napcat_version_hint}"
                self._napcat_unavailable = reason

    def stop(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Stop the graph once, preventing new jobs before waiting for the current one."""
        with self._lock:
            if self._state == "stopped":
                return self.snapshot()
            if self._state == "stopping":
                return self.snapshot()
            if self._state == "created":
                self._state = "stopped"
                return self.snapshot()
            self._state = "stopping"

        errors = self._shutdown_components(
            timeout=timeout, wait_for_job=True
        )
        with self._lock:
            self._state = "stopped"
            if errors:
                self._error = "；".join(errors)
        return self.snapshot()

    def perform_action(self, action: str) -> dict[str, Any]:
        """Perform one fixed recovery action without accepting arbitrary arguments."""
        if not isinstance(action, str) or action not in RUNTIME_ACTIONS:
            raise DesktopRuntimeError("不支持的 runtime 恢复操作")
        with self._action_lock:
            with self._lock:
                if self._state in {"created", "stopping", "stopped"}:
                    raise DesktopRuntimeError("runtime 当前不能执行恢复操作")
            napcat = self.napcat_supervisor
            if napcat is None or self._napcat_unavailable is not None:
                if action == "retry_napcat" and self._napcat_resolver is not None:
                    return self._leave_local_mode()
                raise DesktopRuntimeError(
                    f"NapCat 未启用：{self._napcat_unavailable}"
                    if self._napcat_unavailable
                    else "当前 runtime 未启用 NapCat"
                )
            try:
                if action == "retry_napcat":
                    napcat.retry()
                elif action == "refresh_qr":
                    napcat.refresh_qr()
                else:
                    onebot = self.onebot_service.snapshot()
                    endpoint = onebot.get("endpoint")
                    if not isinstance(endpoint, str) or not endpoint:
                        raise DesktopRuntimeError("OneBot 地址不可用")
                    napcat.restart(endpoint)
            except DesktopRuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001 - recovery trust boundary
                message = safe_error_message(
                    exc,
                    fallback="NapCat 恢复操作失败",
                )
                raise DesktopRuntimeError(message) from exc
            return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe state; readiness requires matching identities."""
        with self._lock:
            internal_state = self._state
            error = self._error
            server = self._web_server
            unavailable = self._napcat_unavailable
        onebot = self.onebot_service.snapshot()
        napcat_enabled = self.napcat_supervisor is not None and unavailable is None
        napcat = self.napcat_supervisor.snapshot() if napcat_enabled else None

        public_state = internal_state
        ready = internal_state == "running" and napcat is None
        if internal_state == "running" and napcat is not None:
            if napcat.get("state") == "error":
                public_state = "error"
                error = safe_error_message(
                    napcat.get("error") or "NapCat 启动失败",
                    fallback="NapCat 启动失败",
                )
            elif napcat.get("online") is True:
                napcat_id = napcat.get("self_id")
                onebot_id = onebot.get("self_id")
                if (
                    onebot.get("connected") is True
                    and napcat_id == self.cfg.qq_uin
                    and onebot_id == self.cfg.qq_uin
                ):
                    public_state = "running"
                    ready = True
                elif onebot.get("connected") is True and onebot_id is not None:
                    public_state = "identity_mismatch"
                else:
                    public_state = "waiting_onebot"
            else:
                public_state = str(napcat.get("state") or "waiting_login")

        web = {
            "ready": server is not None and internal_state == "running",
            "origin": getattr(server, "origin", None),
            "bootstrap_url": getattr(server, "bootstrap_url", None),
        }
        payload: dict[str, Any] = {
            "protocol_version": RUNTIME_PROTOCOL_VERSION,
            "pid": os.getpid(),
            "state": public_state,
            "mode": "napcat" if napcat_enabled else "local",
            "ready": ready,
            "error": (
                safe_error_message(error, fallback="runtime 操作失败")
                if error
                else None
            ),
            "config_path": str(self.config_path),
            "web": web,
            "onebot": onebot,
            "scheduler": self.scheduler.snapshot(),
            "jobs": self.runner.snapshot(),
        }
        payload["napcat"] = (
            napcat
            if napcat is not None
            else {
                "state": "disabled",
                "ready": False,
                "online": False,
                "offline": False,
                "self_id": None,
                "error": unavailable,
            }
        )
        if self.paths is not None:
            payload["paths"] = {
                "roaming_root": str(self.paths.roaming_root),
                "local_root": str(self.paths.local_root),
                "data_dir": str(self.paths.data_dir),
                "logs_dir": str(self.paths.logs_dir),
                "runtime_dir": str(self.paths.runtime_dir),
                "napcat_dir": str(self.paths.napcat_dir),
            }
        return payload

    def _shutdown_components(
        self,
        *,
        timeout: float,
        wait_for_job: bool,
    ) -> list[str]:
        errors: list[str] = []

        if self._scheduler_started:
            try:
                self.scheduler.shutdown(wait=False)
            except Exception:  # noqa: BLE001 - best-effort shutdown
                errors.append("停止调度器失败")
            finally:
                self._scheduler_started = False

        if self._napcat_started and self.napcat_supervisor is not None:
            try:
                self.napcat_supervisor.stop(timeout=timeout)
            except Exception:  # noqa: BLE001
                errors.append("停止 NapCat 失败")
            finally:
                self._napcat_started = False

        server = self._web_server
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                errors.append("停止 Web 服务失败")
            finally:
                try:
                    server.server_close()
                except Exception:  # noqa: BLE001
                    errors.append("关闭 Web 端口失败")
                self._web_server = None

        if wait_for_job:
            try:
                if not self.runner.wait_idle(timeout):
                    errors.append("摘要任务未在退出时限内完成")
            except Exception:  # noqa: BLE001
                errors.append("等待摘要任务失败")

        if self._onebot_started:
            try:
                self.onebot_service.stop(timeout=timeout)
            except Exception:  # noqa: BLE001
                errors.append("停止 OneBot 服务失败")
            finally:
                self._onebot_started = False

        # Ordinary QQ must be launched outside the closed Job Object and only
        # after Web/OneBot/job shutdown has completed. Older test doubles and
        # non-NapCat runtimes intentionally have no restore method.
        if self.napcat_supervisor is not None:
            restore = getattr(
                self.napcat_supervisor,
                "restore_normal_qq",
                None,
            )
            if callable(restore):
                try:
                    restore()
                except Exception:  # noqa: BLE001
                    errors.append("恢复普通 QQ 失败")
        return errors


def _emit_runtime_message(
    output_stream: TextIO,
    event: str,
    **payload: Any,
) -> None:
    message = {
        "protocol_version": RUNTIME_PROTOCOL_VERSION,
        "event": event,
        **payload,
    }
    output_stream.write(
        RUNTIME_MESSAGE_PREFIX
        + json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    )
    output_stream.flush()


def serve_runtime_protocol(
    runtime: Any,
    *,
    input_stream: TextIO,
    output_stream: TextIO,
) -> int:
    """Serve a strict JSON-lines protocol until shutdown or stdin EOF."""
    try:
        ready = runtime.start()
    except Exception as exc:  # noqa: BLE001 - report fatal startup to parent
        _emit_runtime_message(
            output_stream,
            "fatal",
            error=safe_error_message(exc, fallback="runtime 启动失败"),
        )
        try:
            runtime.stop()
        except Exception:
            pass
        return 1

    _emit_runtime_message(output_stream, "ready", snapshot=ready)
    try:
        for raw_line in input_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                _emit_runtime_message(
                    output_stream, "error", error="命令必须是 JSON 对象"
                )
                continue
            if not isinstance(request, dict):
                _emit_runtime_message(
                    output_stream, "error", error="命令必须是 JSON 对象"
                )
                continue

            command = request.get("command")
            if command == "snapshot":
                if set(request) != {"command"}:
                    _emit_runtime_message(
                        output_stream, "error", error="命令字段无效"
                    )
                    continue
                _emit_runtime_message(
                    output_stream, "snapshot", snapshot=runtime.snapshot()
                )
            elif command == "action":
                if set(request) != {"command", "action"}:
                    _emit_runtime_message(
                        output_stream, "error", error="命令字段无效"
                    )
                    continue
                action = request.get("action")
                if not isinstance(action, str) or action not in RUNTIME_ACTIONS:
                    _emit_runtime_message(
                        output_stream,
                        "error",
                        error="不支持的 runtime 恢复操作",
                    )
                    continue
                try:
                    snapshot = runtime.perform_action(action)
                except Exception:  # noqa: BLE001 - never echo action failures verbatim
                    _emit_runtime_message(
                        output_stream,
                        "error",
                        error="runtime 恢复操作失败",
                    )
                    continue
                _emit_runtime_message(
                    output_stream, "snapshot", snapshot=snapshot
                )
            elif command == "shutdown":
                if set(request) != {"command"}:
                    _emit_runtime_message(
                        output_stream, "error", error="命令字段无效"
                    )
                    continue
                break
            else:
                _emit_runtime_message(
                    output_stream,
                    "error",
                    error="未知命令",
                )
    except KeyboardInterrupt:
        pass
    finally:
        stopped = runtime.stop()
        _emit_runtime_message(
            output_stream, "stopped", snapshot=stopped
        )
    return 0


def run_desktop_runtime(
    *,
    environment: Mapping[str, str] | None = None,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> int:
    """CLI entry used by the packaged Electron sidecar supervisor."""
    source = sys.stdin if input_stream is None else input_stream
    sink = sys.stdout if output_stream is None else output_stream
    try:
        paths = DesktopPaths.from_environment(environment)
        runtime = DesktopRuntime.from_paths(paths, environment=environment)
    except Exception as exc:  # noqa: BLE001 - startup protocol must report it
        _emit_runtime_message(
            sink,
            "fatal",
            error=safe_error_message(exc, fallback="runtime 初始化失败"),
        )
        return 1
    return serve_runtime_protocol(
        runtime,
        input_stream=source,
        output_stream=sink,
    )
