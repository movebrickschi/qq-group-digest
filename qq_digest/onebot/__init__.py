"""NapCat / OneBot v11 ingestion for group digests."""

from .pipeline import run_onebot_once
from .bridge import serve_onebot

__all__ = ["run_onebot_once", "serve_onebot"]
