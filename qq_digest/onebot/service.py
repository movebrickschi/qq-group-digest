"""Controllable background lifecycle for the OneBot bridge."""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from urllib.parse import urlparse

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from ..config import AppConfig
from .bridge import (
    EventIngestor,
    _check_token,
    _parse_json_bytes,
    _start_http_webhook,
)
from .store import MessageStore

_RECONNECT_SECONDS = 3.0
_MAX_MESSAGE_BYTES = 16 * 1024 * 1024


class OneBotServiceError(RuntimeError):
    """The controllable OneBot service could not start or stop cleanly."""


class OneBotService:
    """Run OneBot ingestion on a dedicated asyncio thread.

    ``start`` waits only until the listener/connection loop is operational. It does
    not wait for QQ to log in; ``snapshot()['connected']`` and ``self_id`` expose
    that later readiness boundary to the desktop supervisor.
    """

    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._stop_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_stop: asyncio.Event | None = None
        self._ingestor: EventIngestor | None = None
        self._connections: dict[int, str | None] = {}

        self._state = "created"
        self._endpoint: str | None = None
        self._http_endpoint: str | None = None
        self._self_id: str | None = None
        self._error: str | None = None

    def start(self, timeout: float = 10.0) -> None:
        """Start the background service and wait for its local endpoint."""
        with self._lock:
            if self._state in {
                "listening",
                "connecting",
                "connected",
                "reconnecting",
            }:
                return
            if self._thread is not None:
                raise OneBotServiceError("OneBot 服务已结束，不能重复启动")
            self._state = "starting"
            self._thread = threading.Thread(
                target=self._thread_main,
                name="qqdigest-onebot",
                daemon=True,
            )
            thread = self._thread
        thread.start()

        if not self._ready.wait(timeout):
            self.stop(timeout=timeout)
            raise OneBotServiceError("OneBot 服务启动超时")
        with self._lock:
            error = self._error if self._state == "error" else None
        if error is not None:
            thread.join(timeout)
            raise OneBotServiceError(f"OneBot 服务启动失败：{error}")

    def stop(self, timeout: float = 10.0) -> None:
        """Request shutdown and join the service thread; repeated calls are safe."""
        self._stop_requested.set()
        with self._lock:
            thread = self._thread
            loop = self._loop
            async_stop = self._async_stop
            if thread is None:
                self._state = "stopped"
                self._ready.set()
                self._stopped.set()
                return
            if not thread.is_alive():
                return
            if self._state != "error":
                self._state = "stopping"
        if loop is not None and async_stop is not None:
            try:
                loop.call_soon_threadsafe(async_stop.set)
            except RuntimeError:
                pass
        thread.join(timeout)
        if thread.is_alive():
            raise OneBotServiceError("OneBot 服务停止超时")

    def wait(self, timeout: float | None = None) -> bool:
        """Wait until the service thread has exited."""
        return self._stopped.wait(timeout)

    def snapshot(self) -> dict[str, Any]:
        """Return a lock-protected snapshot without exposing access tokens."""
        with self._lock:
            payload: dict[str, Any] = {
                "state": self._state,
                "ready": self._state
                in {
                    "listening",
                    "connecting",
                    "connected",
                    "reconnecting",
                },
                "connected": bool(self._connections)
                if self._cfg.onebot.mode == "reverse_ws"
                else self._state == "connected",
                "mode": self._cfg.onebot.mode,
                "endpoint": self._endpoint,
                "http_endpoint": self._http_endpoint,
                "self_id": self._self_id,
                "error": self._error,
            }
            ingestor = self._ingestor
        payload.update(
            ingestor.snapshot()
            if ingestor is not None
            else {"received": 0, "stored": 0, "skipped": 0}
        )
        return payload

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._serve())
        except Exception as exc:  # noqa: BLE001 - publish service failure
            with self._lock:
                self._state = "error"
                self._error = str(exc)
        finally:
            with self._lock:
                self._loop = None
                self._async_stop = None
            self._ready.set()
            self._stopped.set()

    async def _serve(self) -> None:
        loop = asyncio.get_running_loop()
        async_stop = asyncio.Event()
        with self._lock:
            self._loop = loop
            self._async_stop = async_stop
        if self._stop_requested.is_set():
            async_stop.set()

        store = MessageStore(self._cfg.onebot.db_path)
        ingestor = EventIngestor(store)
        with self._lock:
            self._ingestor = ingestor

        http_server = _start_http_webhook(self._cfg.onebot, ingestor)
        if http_server is not None:
            http_host, http_port = http_server.server_address[:2]
            with self._lock:
                self._http_endpoint = f"http://{http_host}:{http_port}"
        try:
            if self._cfg.onebot.mode == "reverse_ws":
                await self._serve_reverse(async_stop, ingestor)
            elif self._cfg.onebot.mode == "ws":
                await self._serve_forward(async_stop, ingestor)
            else:
                raise ValueError(
                    f"不支持的 onebot.mode：{self._cfg.onebot.mode}"
                )
        finally:
            if http_server is not None:
                http_server.shutdown()
                http_server.server_close()
            with self._lock:
                self._connections.clear()
                self._self_id = None
                if self._state != "error":
                    self._state = "stopped"

    async def _serve_reverse(
        self,
        stop_event: asyncio.Event,
        ingestor: EventIngestor,
    ) -> None:
        cfg = self._cfg.onebot
        path = cfg.path or "/"

        async def handler(websocket: ServerConnection) -> None:
            request_path = urlparse(websocket.request.path).path or "/"
            if path != "/" and request_path.rstrip("/") != path.rstrip("/"):
                await websocket.close(1008, "invalid path")
                return
            headers = {key: value for key, value in websocket.request.headers.items()}
            if not _check_token(headers, cfg.access_token):
                await websocket.close(1008, "invalid token")
                return
            raw_self_id = headers.get("X-Self-ID") or headers.get("x-self-id")
            self_id = str(raw_self_id) if raw_self_id else None
            connection_id = id(websocket)
            self._connection_opened(connection_id, self_id)
            try:
                async for raw in websocket:
                    event = _parse_json_bytes(
                        raw if isinstance(raw, str) else bytes(raw)
                    )
                    if event is None:
                        continue
                    event_self_id = event.get("self_id")
                    if event_self_id is not None:
                        self._connection_identified(
                            connection_id, str(event_self_id)
                        )
                    ingestor.handle_event(event)
            except ConnectionClosed:
                pass
            finally:
                self._connection_closed(connection_id)

        websocket_server = await serve(
            handler,
            cfg.host,
            cfg.port,
            max_size=_MAX_MESSAGE_BYTES,
        )
        try:
            socket = websocket_server.sockets[0]
            bound_host, bound_port = socket.getsockname()[:2]
            with self._lock:
                self._endpoint = f"ws://{bound_host}:{bound_port}{path}"
                self._state = "listening"
                self._error = None
            self._ready.set()
            await stop_event.wait()
        finally:
            websocket_server.close()
            await websocket_server.wait_closed()

    async def _serve_forward(
        self,
        stop_event: asyncio.Event,
        ingestor: EventIngestor,
    ) -> None:
        cfg = self._cfg.onebot
        if not cfg.url:
            raise ValueError("onebot.mode=ws 时必须配置 onebot.url")
        headers = {"User-Agent": "qq-group-digest/desktop-runtime"}
        if cfg.access_token:
            headers["Authorization"] = f"Bearer {cfg.access_token}"
        with self._lock:
            self._endpoint = cfg.url
            self._state = "connecting"
            self._error = None
        self._ready.set()

        while not stop_event.is_set():
            try:
                async with ws_connect(
                    cfg.url,
                    additional_headers=headers,
                    max_size=_MAX_MESSAGE_BYTES,
                    ping_interval=20,
                    ping_timeout=20,
                ) as websocket:
                    with self._lock:
                        self._state = "connected"
                        self._error = None
                    receive_task = asyncio.create_task(
                        self._consume_forward(websocket, ingestor)
                    )
                    stop_task = asyncio.create_task(stop_event.wait())
                    done, pending = await asyncio.wait(
                        {receive_task, stop_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if stop_task in done:
                        return
                    await receive_task
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect loop boundary
                if stop_event.is_set():
                    return
                with self._lock:
                    self._state = "reconnecting"
                    self._self_id = None
                    self._error = str(exc)
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=_RECONNECT_SECONDS
                    )
                except TimeoutError:
                    pass

    async def _consume_forward(self, websocket: Any, ingestor: EventIngestor) -> None:
        async for raw in websocket:
            event = _parse_json_bytes(raw if isinstance(raw, str) else bytes(raw))
            if event is None:
                continue
            event_self_id = event.get("self_id")
            if event_self_id is not None:
                with self._lock:
                    self._self_id = str(event_self_id)
            ingestor.handle_event(event)

    def _connection_opened(
        self, connection_id: int, self_id: str | None
    ) -> None:
        with self._lock:
            self._connections[connection_id] = self_id
            self._self_id = self_id
            self._state = "connected"
            self._error = None

    def _connection_identified(self, connection_id: int, self_id: str) -> None:
        with self._lock:
            if connection_id in self._connections:
                self._connections[connection_id] = self_id
                self._self_id = self_id

    def _connection_closed(self, connection_id: int) -> None:
        with self._lock:
            self._connections.pop(connection_id, None)
            if self._connections:
                self._self_id = next(
                    (
                        value
                        for value in self._connections.values()
                        if value is not None
                    ),
                    None,
                )
            else:
                self._self_id = None
                if self._state not in {"stopping", "stopped", "error"}:
                    self._state = "listening"
