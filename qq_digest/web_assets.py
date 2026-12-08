"""Load the local web console's packaged static assets."""

from __future__ import annotations

import html
from importlib import resources

_ASSET_NAMES = frozenset({"index.html", "app.css", "app.js"})
_CSRF_PLACEHOLDER = "__QQDIGEST_CSRF__"


def _read_asset(name: str) -> str:
    """Read one explicitly allowed UTF-8 asset from the package."""
    if name not in _ASSET_NAMES:
        raise ValueError(f"unsupported web asset: {name}")
    return (
        resources.files(__package__)
        .joinpath("static")
        .joinpath("web")
        .joinpath(name)
        .read_text(encoding="utf-8")
    )


def render_index(csrf_token: str) -> str:
    """Render the index template with a safely escaped CSRF token."""
    escaped_token = html.escape(str(csrf_token), quote=True)
    return _read_asset("index.html").replace(
        _CSRF_PLACEHOLDER, escaped_token, 1
    )


def read_app_css() -> str:
    """Return the shared stylesheet."""
    return _read_asset("app.css")


def read_app_js() -> str:
    """Return the shared browser application script."""
    return _read_asset("app.js")
