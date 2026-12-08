"""OneBot v11 bridge: reverse WebSocket server, forward WS client, HTTP webhook."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from ..config import AppConfig, OneBotConfig
from ..ui import console
from .parse import event_to_message
from .store import MessageStore


class EventIngestor:
    def __init__(self, store: MessageStore) -> None:
        self.store = store
        self.received = 0
        self.stored = 0
        self.skipped = 0
        self._lock = threading.Lock()

    def snapshot(self) -> dict[str, int]:
        """Return a thread-safe, JSON-serializable ingestion counter snapshot."""
        with self._lock:
            return {
                "received": self.received,
                "stored": self.stored,
                "skipped": self.skipped,
            }

    def handle_event(self, event: dict[str, Any]) -> None:
        try:
            self._handle_event_inner(event)
        except Exception as e:
            # Never let a single bad event tear down the NapCat WebSocket.
            console.print(f"[yellow]处理事件失败（已忽略）: {e}[/yellow]")

    def _handle_event_inner(self, event: dict[str, Any]) -> None:
        post_type = event.get("post_type")
        if post_type == "meta_event":
            return
        if post_type != "message":
            return

        with self._lock:
            self.received += 1

        msg = event_to_message(event)
        if msg is None:
            with self._lock:
                self.skipped += 1
            return

        ok = self.store.insert_message(msg, event=event)
        with self._lock:
            if ok:
                self.stored += 1
                preview = (
                    f"{msg.group_name}({msg.group_id}) "
                    f"{msg.sender_name}: {msg.text[:80]}"
                )
                try:
                    console.print(f"[cyan]入库[/cyan] {preview}")
                except Exception:
                    print(f"入库 {preview}", flush=True)
            else:
                self.skipped += 1


def _parse_json_bytes(data: bytes | str) -> dict[str, Any] | None:
    try:
        if isinstance(data, bytes):
            text = data.decode("utf-8")
        else:
            text = data
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _extract_bearer(headers: dict[str, str]) -> str:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    alt = headers.get("x-access-token") or headers.get("X-Access-Token") or ""
    return (alt or auth).strip()


def _check_token(headers: dict[str, str], token: str) -> bool:
    if not token:
        return True
    return _extract_bearer(headers) == token


async def _handle_ws_messages(
    websocket: ServerConnection,
    ingestor: EventIngestor,
    token: str,
) -> None:
    headers = {k: v for k, v in websocket.request.headers.items()}
    if not _check_token(headers, token):
        got = _extract_bearer(headers)
        console.print(
            f"[red]WebSocket 鉴权失败[/red] "
            f"期望 token={token!r} 实际={got!r}"
        )
        await websocket.close(1008, "invalid token")
        return

    self_id = headers.get("X-Self-ID") or headers.get("x-self-id") or "?"
    console.print(f"[green]NapCat 已连接[/green] self_id={self_id}")
    try:
        async for raw in websocket:
            try:
                event = _parse_json_bytes(raw if isinstance(raw, str) else bytes(raw))
                if event:
                    ingestor.handle_event(event)
            except Exception as e:
                console.print(f"[yellow]单条消息处理失败（连接保持）: {e}[/yellow]")
    except ConnectionClosed as e:
        console.print(
            f"[yellow]NapCat WebSocket 已断开[/yellow] code={e.code} reason={e.reason!r}"
        )
    except Exception as e:
        console.print(f"[red]WebSocket 处理异常[/red] {e}")


async def _run_reverse_ws(cfg: OneBotConfig, ingestor: EventIngestor) -> None:
    path = cfg.path or "/"

    async def handler(websocket: ServerConnection) -> None:
        req_path = urlparse(websocket.request.path).path or "/"
        if req_path != path and path != "/":
            # allow exact path, or any path when configured as "/"
            if req_path.rstrip("/") != path.rstrip("/"):
                await websocket.close(1008, "invalid path")
                return
        await _handle_ws_messages(websocket, ingestor, cfg.access_token)

    console.print(
        f"反向 WebSocket 监听: ws://{cfg.host}:{cfg.port}{path} "
        f"(NapCat websocketClients.url 指向此处)"
    )
    async with serve(handler, cfg.host, cfg.port, max_size=16 * 1024 * 1024):
        await asyncio.Future()


async def _run_forward_ws(cfg: OneBotConfig, ingestor: EventIngestor) -> None:
    url = cfg.url
    if not url:
        raise ValueError("onebot.mode=ws 时必须配置 onebot.url")

    headers = {"User-Agent": "qq-group-digest/onebot"}
    if cfg.access_token:
        headers["Authorization"] = f"Bearer {cfg.access_token}"

    console.print(f"正向 WebSocket 连接 NapCat: {url}")
    while True:
        try:
            async with ws_connect(
                url,
                additional_headers=headers,
                max_size=16 * 1024 * 1024,
                ping_interval=20,
                ping_timeout=20,
            ) as websocket:
                console.print("[green]已连接到 NapCat WebSocket[/green]")
                async for raw in websocket:
                    event = _parse_json_bytes(
                        raw if isinstance(raw, str) else bytes(raw)
                    )
                    if event:
                        ingestor.handle_event(event)
        except Exception as e:
            console.print(f"[yellow]WS 断开/失败: {e}；3 秒后重连[/yellow]")
            await asyncio.sleep(3)


def _start_http_webhook(
    cfg: OneBotConfig,
    ingestor: EventIngestor,
) -> ThreadingHTTPServer | None:
    if not cfg.enable_http_webhook:
        return None

    webhook_path = cfg.http_webhook_path or "/onebot/event"
    token = cfg.access_token

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path.rstrip("/") != webhook_path.rstrip("/"):
                self.send_response(404)
                self.end_headers()
                return
            headers = {k: v for k, v in self.headers.items()}
            if not _check_token(headers, token):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"unauthorized")
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b"{}"
            event = _parse_json_bytes(body)
            if event:
                ingestor.handle_event(event)
            self.send_response(204)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if urlparse(self.path).path in {"/", "/health"}:
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"ok")
                return
            self.send_response(404)
            self.end_headers()

    # Use a separate port when reverse_ws already owns cfg.port. An explicit zero
    # requests an ephemeral port and must not be mistaken for a missing value.
    if cfg.http_port is not None:
        port = cfg.http_port
    elif cfg.mode == "reverse_ws" and cfg.port:
        port = cfg.port + 1
    else:
        port = cfg.port
    server = ThreadingHTTPServer((cfg.host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    console.print(
        f"HTTP Webhook: http://{cfg.host}:{port}{webhook_path} "
        f"(NapCat httpClients.url 指向此处)"
    )
    return server


async def _async_serve(cfg: AppConfig, store: MessageStore) -> None:
    ob = cfg.onebot
    ingestor = EventIngestor(store)
    http_server = _start_http_webhook(ob, ingestor)
    try:
        if ob.mode == "ws":
            await _run_forward_ws(ob, ingestor)
        else:
            await _run_reverse_ws(ob, ingestor)
    finally:
        if http_server is not None:
            http_server.shutdown()


def serve_onebot(cfg: AppConfig) -> None:
    """Block and ingest OneBot events until interrupted."""
    ob = cfg.onebot
    store = MessageStore(ob.db_path)
    console.rule("[bold]OneBot 接入[/bold]")
    console.print(f"mode: {ob.mode}")
    console.print(f"db: {ob.db_path}")
    stats = store.stats()
    console.print(
        f"已有消息: {stats['messages']} / 群: {stats['groups']}"
    )
    try:
        asyncio.run(_async_serve(cfg, store))
    except KeyboardInterrupt:
        console.print("已停止 OneBot 接入")
