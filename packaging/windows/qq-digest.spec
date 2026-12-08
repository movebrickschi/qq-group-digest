# PyInstaller one-folder specification for the Electron-managed JSONL sidecar.
from pathlib import Path

root = Path(SPECPATH).resolve().parents[1]
static_root = root / "qq_digest/static"

analysis = Analysis(
    [str(Path(SPECPATH) / "sidecar_entry.py")],
    pathex=[str(root)],
    binaries=[],
    datas=[(str(static_root), "qq_digest/static")],
    hiddenimports=[
        "qq_digest.desktop.runtime",
        "qq_digest.desktop.setup",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="qq-digest",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)

collection = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    name="qq-digest",
)
