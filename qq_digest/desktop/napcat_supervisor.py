"""Windows-owned NapCat process tree and login monitoring.

The launcher is created suspended, attached to a kill-on-close Job Object, and
only then resumed. This closes the normal race where QQ could spawn before the
supervisor establishes ownership.
"""

from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from .napcat import (
    NapCatConfigWriter,
    NapCatError,
    NapCatLaunchPlan,
    NapCatLoginAdapter,
    NapCatLoginSnapshot,
    NapCatWebUIClient,
    generate_napcat_secret,
)

_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_STILL_ACTIVE = 259
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_INFINITE = 0xFFFFFFFF
# How many consecutive unusable login replies end the session.  Deliberately not
# the discovery budget: that one measures how long a cold start may take, while
# this one measures how long a reachable WebUI may keep answering nonsense.
_LOGIN_FAILURE_BUDGET = 4


class NapCatProcessError(NapCatError):
    """NapCat process ownership or lifecycle failed."""


class _OwnedProcess(Protocol):
    def start(self, plan: NapCatLaunchPlan) -> None: ...

    def stop(self, timeout: float = 10.0) -> None: ...

    def snapshot(self) -> dict[str, Any]: ...


class _Win32APIProtocol(Protocol):
    def create_job(self) -> Any: ...

    def set_kill_on_close(self, job: Any) -> None: ...

    def create_suspended(
        self,
        executable: Path,
        argv: tuple[str, ...],
        cwd: Path,
        environment: dict[str, str],
    ) -> tuple[Any, Any, int]: ...

    def assign_process(self, job: Any, process: Any) -> None: ...

    def resume_thread(self, thread: Any) -> None: ...

    def is_process_active(self, process: Any) -> bool: ...

    def terminate_job(self, job: Any, exit_code: int) -> None: ...

    def wait_process(self, process: Any, timeout: float) -> bool: ...

    def close_handle(self, handle: Any) -> None: ...


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _Win32JobAPI:
    """Small ctypes boundary, isolated so lifecycle ordering is unit-testable."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise NapCatProcessError("NapCat Job Object 仅支持 Windows")
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_signatures()

    def _configure_signatures(self) -> None:
        kernel = self._kernel32
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.CreateProcessW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW),
            ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        kernel.CreateProcessW.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel.ResumeThread.restype = wintypes.DWORD
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.TerminateJobObject.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL

    @staticmethod
    def _raise(operation: str) -> None:
        code = ctypes.get_last_error()
        raise OSError(code, f"{operation} failed")

    def create_job(self) -> Any:
        handle = self._kernel32.CreateJobObjectW(None, None)
        if not handle:
            self._raise("CreateJobObjectW")
        return handle

    def set_kill_on_close(self, job: Any) -> None:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            self._raise("SetInformationJobObject")

    def create_suspended(
        self,
        executable: Path,
        argv: tuple[str, ...],
        cwd: Path,
        environment: dict[str, str],
    ) -> tuple[Any, Any, int]:
        command_line = subprocess.list2cmdline([str(executable), *argv])
        command_buffer = ctypes.create_unicode_buffer(command_line)
        normalized_environment = {
            str(key): str(value)
            for key, value in environment.items()
            if "\x00" not in str(key)
            and "=" not in str(key)
            and "\x00" not in str(value)
        }
        environment_text = "\x00".join(
            f"{key}={value}"
            for key, value in sorted(
                normalized_environment.items(), key=lambda item: item[0].casefold()
            )
        ) + "\x00\x00"
        environment_buffer = ctypes.create_unicode_buffer(environment_text)
        startup = _STARTUPINFOW()
        startup.cb = ctypes.sizeof(startup)
        process = _PROCESS_INFORMATION()
        flags = _CREATE_SUSPENDED | _CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW
        if not self._kernel32.CreateProcessW(
            str(executable),
            command_buffer,
            None,
            None,
            False,
            flags,
            ctypes.cast(environment_buffer, ctypes.c_void_p),
            str(cwd),
            ctypes.byref(startup),
            ctypes.byref(process),
        ):
            self._raise("CreateProcessW")
        return process.hProcess, process.hThread, int(process.dwProcessId)

    def assign_process(self, job: Any, process: Any) -> None:
        if not self._kernel32.AssignProcessToJobObject(job, process):
            self._raise("AssignProcessToJobObject")

    def resume_thread(self, thread: Any) -> None:
        if self._kernel32.ResumeThread(thread) == 0xFFFFFFFF:
            self._raise("ResumeThread")

    def is_process_active(self, process: Any) -> bool:
        code = wintypes.DWORD()
        if not self._kernel32.GetExitCodeProcess(process, ctypes.byref(code)):
            self._raise("GetExitCodeProcess")
        return int(code.value) == _STILL_ACTIVE

    def terminate_job(self, job: Any, exit_code: int) -> None:
        if not self._kernel32.TerminateJobObject(job, exit_code):
            error = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED commonly means every process already exited.
            if error != 5:
                raise OSError(error, "TerminateJobObject failed")

    def wait_process(self, process: Any, timeout: float) -> bool:
        milliseconds = _INFINITE if timeout < 0 else min(int(timeout * 1000), 0xFFFFFFFE)
        result = self._kernel32.WaitForSingleObject(process, milliseconds)
        if result == _WAIT_OBJECT_0:
            return True
        if result == _WAIT_TIMEOUT:
            return False
        self._raise("WaitForSingleObject")
        return False

    def close_handle(self, handle: Any) -> None:
        if handle and not self._kernel32.CloseHandle(handle):
            self._raise("CloseHandle")


class WindowsJobProcess:
    """Own exactly the process tree created from one NapCat launch plan."""

    def __init__(
        self,
        *,
        api: _Win32APIProtocol | None = None,
        base_environment: Mapping[str, str] | None = None,
    ) -> None:
        self._api = api
        self._base_environment = dict(os.environ if base_environment is None else base_environment)
        self._lock = threading.RLock()
        self._job: Any | None = None
        self._process: Any | None = None
        self._pid: int | None = None

    def _get_api(self) -> _Win32APIProtocol:
        if self._api is None:
            self._api = _Win32JobAPI()
        return self._api

    def start(self, plan: NapCatLaunchPlan) -> None:
        with self._lock:
            if self._job is not None or self._process is not None:
                raise NapCatProcessError("NapCat 进程已启动")
        api = self._get_api()
        job = None
        process = None
        thread = None
        try:
            job = api.create_job()
            api.set_kill_on_close(job)
            environment = dict(self._base_environment)
            environment.update(plan.environment)
            process, thread, pid = api.create_suspended(
                plan.executable,
                plan.argv,
                plan.cwd,
                environment,
            )
            api.assign_process(job, process)
            api.resume_thread(thread)
            api.close_handle(thread)
            thread = None
        except Exception as exc:  # noqa: BLE001 - Win32 rollback boundary
            if job is not None:
                try:
                    api.terminate_job(job, 1)
                except Exception:
                    pass
            for handle in (thread, process, job):
                if handle is not None:
                    try:
                        api.close_handle(handle)
                    except Exception:
                        pass
            raise NapCatProcessError("无法建立 NapCat 进程所有权") from exc
        with self._lock:
            self._job = job
            self._process = process
            self._pid = pid

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            process = self._process
            pid = self._pid
            owned = self._job is not None and process is not None
        running = False
        if process is not None:
            try:
                running = self._get_api().is_process_active(process)
            except Exception:
                running = False
        return {
            "owned": owned,
            "running": running,
            "pid": pid,
            "exit_code": None,
        }

    def stop(self, timeout: float = 10.0) -> None:
        with self._lock:
            job = self._job
            process = self._process
            self._job = None
            self._process = None
            self._pid = None
        if job is None and process is None:
            return
        api = self._get_api()
        errors: list[BaseException] = []
        if job is not None:
            try:
                api.terminate_job(job, 0)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if process is not None:
            try:
                if not api.wait_process(process, timeout):
                    errors.append(TimeoutError("NapCat 进程树停止超时"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        for handle in (process, job):
            if handle is not None:
                try:
                    api.close_handle(handle)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
        if errors:
            raise NapCatProcessError("停止 NapCat 进程树失败") from errors[0]


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


_NORMAL_QQ_ENVIRONMENT_DENYLIST = frozenset(
    {
        "ELECTRON_RUN_AS_NODE",
        "NODE_OPTIONS",
        "QQDIGEST_NAPCAT_ROOT",
        "QQDIGEST_QQ_EXECUTABLE",
    }
)
_NORMAL_QQ_SECRET_MARKERS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
    "COOKIE",
)


def clean_normal_qq_environment(
    environment: Mapping[str, str],
) -> dict[str, str]:
    """Remove injection controls and credentials before launching ordinary QQ."""
    clean: dict[str, str] = {}
    for raw_key, raw_value in environment.items():
        key = str(raw_key)
        value = str(raw_value)
        upper = key.upper()
        if (
            not key
            or "\x00" in key
            or "=" in key
            or "\x00" in value
            or upper.startswith("NAPCAT_")
            or upper in _NORMAL_QQ_ENVIRONMENT_DENYLIST
            or any(marker in upper for marker in _NORMAL_QQ_SECRET_MARKERS)
        ):
            continue
        clean[key] = value
    return clean


def _launch_normal_qq(
    executable: Path,
    environment: Mapping[str, str],
) -> int:
    creation_flags = 0
    if os.name == "nt":
        creation_flags = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
        creation_flags |= int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    process = subprocess.Popen(  # noqa: S603 - executable was validated at setup
        (str(executable),),
        cwd=str(executable.parent),
        env=dict(environment),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        close_fds=True,
        creationflags=creation_flags,
    )
    return int(process.pid)


from . import diagnostics as _diagnostics


class _OwnedProcessExited(NapCatProcessError):
    """The process in the owned Job Object is no longer active."""


class _PermanentNapCatError(NapCatProcessError):
    """A configuration or identity failure that must not be retried."""


class NapCatSupervisor:
    """Prepare, launch, recover, monitor, and stop one owned NapCat session."""

    def __init__(
        self,
        *,
        release_root: Path,
        qq_executable: Path,
        work_dir: Path,
        target_uin: str,
        onebot_token: str,
        process: _OwnedProcess | None = None,
        process_probe: Callable[[], list[int]] | None = None,
        port_factory: Callable[[], int] = _free_loopback_port,
        client_discover: Callable[[int, str], Any] | None = None,
        poll_interval: float = 0.75,
        discovery_policy: _diagnostics.RetryPolicy | None = None,
        max_process_restarts: int = 2,
        base_environment: Mapping[str, str] | None = None,
        normal_qq_launcher: Callable[[Path, Mapping[str, str]], int] | None = None,
    ) -> None:
        if poll_interval <= 0 or poll_interval > 30:
            raise ValueError("NapCat 轮询间隔无效")
        if (
            isinstance(max_process_restarts, bool)
            or not isinstance(max_process_restarts, int)
            or not 0 <= max_process_restarts <= 10
        ):
            raise ValueError("NapCat 自动重启次数无效")
        self.release_root = Path(release_root)
        self.qq_executable = Path(qq_executable)
        self.work_dir = Path(work_dir)
        self.target_uin = str(target_uin)
        self.onebot_token = str(onebot_token)
        self._base_environment = dict(
            os.environ if base_environment is None else base_environment
        )
        self._process = process or WindowsJobProcess(
            base_environment=self._base_environment
        )
        self._normal_qq_launcher = normal_qq_launcher or _launch_normal_qq
        if process_probe is None:
            from .setup import running_qq_pids

            process_probe = running_qq_pids
        self._process_probe = process_probe
        self._port_factory = port_factory
        self._client_discover = client_discover or (
            lambda port, token: NapCatWebUIClient.discover(port, token)
        )
        self._poll_interval = float(poll_interval)
        # An injected QQ needs roughly six seconds before its WebUI binds, so the
        # window has to outlast a cold start on a machine slower than the one this
        # was measured on.
        self._discovery_policy = discovery_policy or _diagnostics.RetryPolicy(
            max_attempts=10,
            initial_delay=0.5,
            multiplier=1.5,
            max_delay=2.5,
            timeout=30.0,
        )
        self._max_process_restarts = max_process_restarts
        self._writer = NapCatConfigWriter(self.work_dir)

        self._lock = threading.RLock()
        self._adapter_lock = threading.RLock()
        self._process_operation_lock = threading.RLock()
        self._restore_lock = threading.RLock()
        self._operation_condition = threading.Condition()
        self._operation_active = False
        self._operation_error: str | None = None
        self._stop_event = threading.Event()
        self._monitor_cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: Any | None = None
        self._adapter: NapCatLoginAdapter | None = None
        self._state = "created"
        self._error: str | None = None
        self._login = NapCatLoginSnapshot(state="created")
        self._webui_token: str | None = None
        self._webui_port: int | None = None
        self._onebot_url: str | None = None
        self._session_owned = False
        self._restore_eligible = False
        self._restore_finalized = False
        self._normal_qq_restored = False

    def __repr__(self) -> str:
        with self._lock:
            state = self._state
        return f"NapCatSupervisor(state={state!r}, target_set={bool(self.target_uin)})"

    def _publish_error(self, message: str) -> None:
        safe = _diagnostics.safe_error_message(
            message,
            fallback="NapCat 操作失败",
        )
        with self._lock:
            if self._state in {"stopping", "stopped"}:
                return
            self._state = "error"
            self._error = safe
            self._login = NapCatLoginSnapshot(state="error", error=safe)

    def _publish_login(self, login: NapCatLoginSnapshot) -> None:
        with self._lock:
            if self._state in {"stopping", "stopped"}:
                return
            self._login = login
            self._state = login.state
            self._error = login.error

    def _launch_owned_process(self, onebot_url: str) -> None:
        webui_port = self._port_factory()
        webui_token = generate_napcat_secret()
        try:
            self._writer.write(
                webui_port=webui_port,
                webui_token=webui_token,
                onebot_url=onebot_url,
                onebot_token=self.onebot_token,
                uin=self.target_uin,
            )
            plan = NapCatLaunchPlan.create(
                release_root=self.release_root,
                qq_executable=self.qq_executable,
                work_dir=self.work_dir,
                webui_port=webui_port,
                webui_token=webui_token,
                uin=self.target_uin,
            )
            with self._process_operation_lock:
                if self._stop_event.is_set():
                    raise _diagnostics.RetryCancelledError("NapCat 启动已取消")
                self._process.start(plan)
        except Exception as exc:  # noqa: BLE001 - process/config rollback boundary
            try:
                with self._process_operation_lock:
                    self._process.stop(timeout=2.0)
            except Exception:
                pass
            try:
                self._writer.neutralize_ephemeral_credentials(
                    uin=self.target_uin
                )
            except Exception:
                pass
            with self._lock:
                self._webui_port = None
                self._webui_token = None
            if isinstance(exc, _diagnostics.RetryCancelledError):
                raise
            raise NapCatProcessError("NapCat 启动失败") from exc

        with self._restore_lock:
            self._session_owned = True
            self._restore_eligible = False
            self._restore_finalized = False
            self._normal_qq_restored = False
        with self._lock:
            self._webui_port = webui_port
            self._webui_token = webui_token
            self._state = "waiting_webui"
            self._error = None
            self._login = NapCatLoginSnapshot(state="waiting_webui")

    def _start_monitor_thread(self) -> None:
        cancel = threading.Event()
        thread = threading.Thread(
            target=self._monitor,
            args=(cancel,),
            name="qqdigest-napcat-monitor",
            daemon=True,
        )
        with self._lock:
            current = self._thread
            if current is not None and current.is_alive():
                raise NapCatProcessError("NapCat 监控已启动")
            self._monitor_cancel = cancel
            self._thread = thread
        thread.start()

    def start(self, onebot_url: str) -> dict[str, Any]:
        """Launch one owned NapCat session, tolerating other QQ clients.

        The hook swaps QQ's entry point before its launcher runs, so the injected
        client never joins the single-instance handshake an ordinary QQ performs.
        A second account can therefore stay logged in normally: this session only
        ever owns the process tree inside its own job object.
        """
        with self._lock:
            if self._state != "created":
                raise NapCatProcessError("NapCat supervisor 不能重复启动")
            self._state = "starting"
            self._error = None
            self._onebot_url = onebot_url
        try:
            self._launch_owned_process(onebot_url)
            self._start_monitor_thread()
        except Exception as exc:
            if isinstance(exc, _diagnostics.RetryCancelledError):
                self._publish_error("NapCat 启动已取消")
                raise NapCatProcessError("NapCat 启动已取消") from exc
            self._publish_error("NapCat 启动失败")
            if isinstance(exc, NapCatProcessError):
                raise
            raise NapCatProcessError("NapCat 启动失败") from exc
        return self.snapshot()

    @staticmethod
    def _process_is_running(value: Mapping[str, Any]) -> bool:
        return value.get("owned") is True and value.get("running") is True

    def _process_snapshot(self) -> dict[str, Any]:
        try:
            value = self._process.snapshot()
        except Exception as exc:  # noqa: BLE001 - process inspection boundary
            raise _OwnedProcessExited("NapCat 进程状态不可用") from exc
        if not isinstance(value, dict):
            raise _OwnedProcessExited("NapCat 进程状态不可用")
        return value

    def _is_cancelled(self, cancel: threading.Event) -> bool:
        return self._stop_event.is_set() or cancel.is_set()

    def _discover_client(self, cancel: threading.Event) -> Any:
        with self._lock:
            port = self._webui_port
            token = self._webui_token
        if port is None or token is None:
            raise NapCatProcessError("NapCat WebUI 配置缺失")

        def discover(_attempt: int) -> Any:
            if not self._process_is_running(self._process_snapshot()):
                raise _OwnedProcessExited("NapCat 进程意外退出")
            return self._client_discover(port, token)

        return self._discovery_policy.run(
            discover,
            retry_if=lambda error: not isinstance(error, _OwnedProcessExited),
            wait=cancel.wait,
            cancelled=lambda: self._is_cancelled(cancel),
        )

    def _attach_client(self, client: Any) -> NapCatLoginAdapter:
        adapter = NapCatLoginAdapter(client, target_uin=self.target_uin)
        with self._adapter_lock:
            self._adapter = adapter
        with self._lock:
            self._client = client
            self._state = "waiting_login"
            self._error = None
            self._login = NapCatLoginSnapshot(state="waiting_login")
        return adapter

    def _detach_client(self, client: Any | None) -> None:
        with self._adapter_lock:
            self._adapter = None
        with self._lock:
            if client is None or self._client is client:
                self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _restart_owned_in_monitor(self, cancel: threading.Event) -> dict[str, Any]:
        with self._lock:
            onebot_url = self._onebot_url
        if not onebot_url:
            raise _PermanentNapCatError("OneBot 地址不可用")
        with self._process_operation_lock:
            try:
                self._process.stop(timeout=2.0)
            except Exception as exc:  # noqa: BLE001
                raise NapCatProcessError("无法释放旧 NapCat 进程") from exc
            if self._is_cancelled(cancel):
                raise _diagnostics.RetryCancelledError("NapCat 恢复已取消")
            self._launch_owned_process(onebot_url)
        return self.snapshot()

    def _run_singleflight(self, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        with self._operation_condition:
            if self._operation_active:
                while self._operation_active and not self._stop_event.is_set():
                    self._operation_condition.wait(0.1)
                if self._stop_event.is_set():
                    raise NapCatProcessError("NapCat 已停止")
                if self._operation_error:
                    raise NapCatProcessError(self._operation_error)
                return self.snapshot()
            self._operation_active = True
            self._operation_error = None

        published_error: str | None = None
        try:
            return operation()
        except _diagnostics.RetryCancelledError as exc:
            published_error = "NapCat 恢复已取消"
            raise NapCatProcessError(published_error) from exc
        except NapCatProcessError as exc:
            published_error = _diagnostics.safe_error_message(
                str(exc), fallback="NapCat 恢复失败"
            )
            raise
        except Exception as exc:  # noqa: BLE001 - single-flight trust boundary
            published_error = "NapCat 恢复失败"
            raise NapCatProcessError(published_error) from exc
        finally:
            with self._operation_condition:
                self._operation_error = published_error
                self._operation_active = False
                self._operation_condition.notify_all()

    def _monitor(self, cancel: threading.Event) -> None:
        client: Any | None = None
        process_restarts = 0
        webui_failures = 0
        try:
            while not self._is_cancelled(cancel):
                try:
                    client = self._discover_client(cancel)
                    adapter = self._attach_client(client)
                    while not self._is_cancelled(cancel):
                        if not self._process_is_running(self._process_snapshot()):
                            raise _OwnedProcessExited("NapCat 进程意外退出")
                        with self._adapter_lock:
                            if self._adapter is not adapter:
                                break
                            login = adapter.poll()
                        if self._is_cancelled(cancel):
                            return
                        if login.state == "error":
                            if login.error == "登录账号与配置不匹配":
                                raise _PermanentNapCatError(login.error)
                            webui_failures += 1
                            if webui_failures >= _LOGIN_FAILURE_BUDGET:
                                raise NapCatProcessError(
                                    "NapCat WebUI 在重试时限内不可用"
                                )
                            self._detach_client(client)
                            client = None
                            with self._lock:
                                self._state = "waiting_webui"
                                self._error = None
                                self._login = NapCatLoginSnapshot(
                                    state="waiting_webui"
                                )
                            if cancel.wait(
                                self._discovery_policy.delay_after(webui_failures)
                            ):
                                return
                            break
                        webui_failures = 0
                        self._publish_login(login)
                        if cancel.wait(self._poll_interval):
                            return
                    continue
                except _OwnedProcessExited:
                    self._detach_client(client)
                    client = None
                    if process_restarts >= self._max_process_restarts:
                        self._publish_error("NapCat 进程反复退出")
                        return
                    process_restarts += 1
                    if cancel.wait(
                        self._discovery_policy.delay_after(process_restarts)
                    ):
                        return
                    self._run_singleflight(
                        lambda: self._restart_owned_in_monitor(cancel)
                    )
                    continue
                except _diagnostics.RetryCancelledError:
                    return
                except _diagnostics.RetryExhaustedError:
                    self._publish_error("NapCat WebUI 在重试时限内不可用")
                    return
                except _PermanentNapCatError as exc:
                    self._publish_error(str(exc))
                    return
                except NapCatProcessError as exc:
                    self._publish_error(str(exc))
                    return
                except Exception:
                    self._publish_error("NapCat WebUI 暂时不可用")
                    return
        finally:
            self._detach_client(client)
            current = threading.current_thread()
            with self._lock:
                if self._thread is current:
                    self._thread = None

    def _halt_monitor(self, timeout: float = 5.0) -> None:
        with self._lock:
            thread = self._thread
            cancel = self._monitor_cancel
        cancel.set()
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            thread.join(timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def retry(self) -> dict[str, Any]:
        """Retry WebUI discovery, restarting only when the owned process is gone."""
        try:
            process = self._process_snapshot()
        except _OwnedProcessExited:
            process = {"owned": True, "running": False}
        if not self._process_is_running(process):
            return self.restart()

        def operation() -> dict[str, Any]:
            self._halt_monitor()
            with self._lock:
                if self._state in {"stopping", "stopped", "created"}:
                    raise NapCatProcessError("NapCat 当前不能重试")
                self._state = "waiting_webui"
                self._error = None
                self._login = NapCatLoginSnapshot(state="waiting_webui")
            self._start_monitor_thread()
            return self.snapshot()

        return self._run_singleflight(operation)

    def refresh_qr(self) -> dict[str, Any]:
        """Refresh the current QR code without exposing the WebUI client."""

        def operation() -> dict[str, Any]:
            with self._adapter_lock:
                adapter = self._adapter
                if adapter is None:
                    raise NapCatProcessError("NapCat 二维码尚不可刷新")
                login = adapter.refresh_qr()
            if login.state == "error":
                raise NapCatProcessError(login.error or "刷新二维码失败")
            self._publish_login(login)
            return self.snapshot()

        return self._run_singleflight(operation)

    def restart(self, onebot_url: str | None = None) -> dict[str, Any]:
        """Release the old Job Object before creating one new owned process tree."""

        def operation() -> dict[str, Any]:
            with self._lock:
                endpoint = onebot_url or self._onebot_url
                if self._state in {"stopping", "stopped", "created"}:
                    raise NapCatProcessError("NapCat 当前不能重新启动")
            if not endpoint:
                raise NapCatProcessError("OneBot 地址不可用")
            self._halt_monitor()
            with self._process_operation_lock:
                try:
                    self._process.stop(timeout=5.0)
                except Exception as exc:  # noqa: BLE001
                    raise NapCatProcessError("无法释放旧 NapCat 进程") from exc
                if self._stop_event.is_set():
                    raise NapCatProcessError("NapCat 已停止")
                self._launch_owned_process(endpoint)
            with self._lock:
                self._onebot_url = endpoint
            self._start_monitor_thread()
            return self.snapshot()

        return self._run_singleflight(operation)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            state = self._state
            error = self._error
            login = self._login
        try:
            process = self._process.snapshot()
        except Exception:
            process = {
                "owned": False,
                "running": False,
                "pid": None,
                "exit_code": None,
            }
        payload = login.to_dict()
        payload.update(
            {
                "state": state,
                "ready": login.online and process.get("running") is True,
                "error": error,
                "process": process,
            }
        )
        return payload

    def stop(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._state == "stopped":
                return
            if self._state == "created":
                self._state = "stopped"
                self._stop_event.set()
                return
            self._state = "stopping"
            thread = self._thread
            cancel = self._monitor_cancel
        with self._restore_lock:
            session_owned = self._session_owned
        try:
            before_stop = self._process.snapshot()
        except Exception:
            before_stop = {}
        ownership_confirmed = (
            session_owned
            and before_stop.get("owned") is True
            and isinstance(before_stop.get("pid"), int)
            and not isinstance(before_stop.get("pid"), bool)
            and before_stop.get("pid", 0) > 0
        )

        self._stop_event.set()
        cancel.set()
        with self._operation_condition:
            self._operation_condition.notify_all()

        process_error: BaseException | None = None
        credential_error: BaseException | None = None
        try:
            with self._process_operation_lock:
                self._process.stop(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            process_error = exc
        try:
            self._writer.neutralize_ephemeral_credentials(
                uin=self.target_uin
            )
        except Exception as exc:  # noqa: BLE001 - security cleanup boundary
            credential_error = exc
        if thread is not None and thread.is_alive():
            thread.join(timeout)

        cleanup_succeeded = process_error is None and credential_error is None
        with self._restore_lock:
            self._session_owned = False
            self._restore_eligible = ownership_confirmed and cleanup_succeeded
            self._restore_finalized = not self._restore_eligible
        with self._lock:
            self._thread = None
            self._client = None
            self._webui_token = None
            self._webui_port = None
            self._state = "stopped"
            self._login = NapCatLoginSnapshot(state="stopped")
            self._error = None if cleanup_succeeded else "停止 NapCat 失败"
        with self._adapter_lock:
            self._adapter = None
        if not cleanup_succeeded:
            cause = process_error or credential_error
            raise NapCatProcessError("停止 NapCat 失败") from cause

    def restore_normal_qq(self) -> bool:
        """Launch ordinary QQ once, only after verified owned cleanup completed."""
        with self._lock:
            if self._state != "stopped":
                return False
        with self._restore_lock:
            if self._normal_qq_restored:
                return True
            if self._restore_finalized or not self._restore_eligible:
                self._restore_finalized = True
                self._restore_eligible = False
                return False
            # Finalize before probing/launching so concurrent or repeated calls
            # can never create two ordinary QQ processes.
            self._restore_finalized = True
            self._restore_eligible = False
            try:
                existing = [
                    int(pid) for pid in self._process_probe() if int(pid) > 0
                ]
            except Exception as exc:  # noqa: BLE001 - process inventory boundary
                with self._lock:
                    self._error = "无法确认 QQ 退出状态"
                raise NapCatProcessError("无法确认 QQ 退出状态") from exc
            if existing:
                return False
            environment = clean_normal_qq_environment(
                self._base_environment
            )
            try:
                pid = self._normal_qq_launcher(
                    self.qq_executable,
                    environment,
                )
            except Exception as exc:  # noqa: BLE001 - detached process boundary
                with self._lock:
                    self._error = "普通 QQ 启动失败"
                raise NapCatProcessError("普通 QQ 启动失败") from exc
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                with self._lock:
                    self._error = "普通 QQ 启动失败"
                raise NapCatProcessError("普通 QQ 启动失败")
            self._normal_qq_restored = True
            return True


__all__ = [
    "NapCatProcessError",
    "NapCatSupervisor",
    "WindowsJobProcess",
    "clean_normal_qq_environment",
]
