"""Shared Rich console with UTF-8-safe Windows stdio."""

from __future__ import annotations

import sys

from rich.console import Console


def _force_utf8(stream: object, errors: str) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors=errors)
        except Exception:
            pass


def configure_stdio() -> None:
    """Force UTF-8 on stdin/stdout/stderr and the Windows console code page.

    stdin matters as much as the output streams: Electron writes the sidecar
    protocol as UTF-8, so leaving stdin on the ANSI code page turns a request
    carrying a path like ``F:\\我的文档\\Documents`` into mojibake, and setup then
    rejects a directory that exists. Input decodes strictly so such corruption
    fails loudly instead of substituting U+FFFD into a filesystem path.
    """
    _force_utf8(sys.stdin, "strict")
    for stream in (sys.stdout, sys.stderr):
        _force_utf8(stream, "replace")
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass


configure_stdio()

# Avoid Rich legacy GBK Win32 renderer (causes 乱码 / crashes on emoji).
console = Console(legacy_windows=False, soft_wrap=True)
