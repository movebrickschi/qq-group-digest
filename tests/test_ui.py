"""Stdio configuration shared by the CLI and the Electron-managed sidecar."""

from __future__ import annotations

import sys
from typing import Any

import pytest

from qq_digest.ui import configure_stdio


class _Stream:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def reconfigure(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


def test_configure_stdio_forces_utf8_on_input_as_well_as_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin, stdout, stderr = _Stream(), _Stream(), _Stream()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    configure_stdio()

    # Output replaces so a stray glyph never aborts a run; input stays strict so a
    # decode fault surfaces instead of silently corrupting a filesystem path.
    assert stdin.calls == [{"encoding": "utf-8", "errors": "strict"}]
    assert stdout.calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert stderr.calls == [{"encoding": "utf-8", "errors": "replace"}]


def test_configure_stdio_tolerates_streams_without_reconfigure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A windowed build detaches stdio entirely; startup must not depend on it.
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", object())
    monkeypatch.setattr(sys, "stderr", None)

    configure_stdio()
