"""PyInstaller entry point that preserves ``qq_digest`` package semantics."""

from qq_digest.__main__ import main


if __name__ == "__main__":
    raise SystemExit(main())
