"""Derive the Windows application icons from the committed source artwork.

The source PNG is a square with opaque corners.  Shipping it unchanged would
put black wedges around the icon everywhere Windows composites it over another
surface -- the taskbar, the title bar, Alt+Tab -- so the corners are cut here
instead of being hand-edited into an opaque binary nobody can regenerate.

Run after changing ``packaging/windows/app-icon-source.png``:

    python scripts/build_icons.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "packaging" / "windows" / "app-icon-source.png"
ICO_PATH = ROOT / "desktop" / "build" / "icon.ico"
PNG_PATH = ROOT / "desktop" / "src" / "assets" / "app-icon.png"

# 16 and 20 are the taskbar and title bar; 256 is what Explorer's large view and
# the installer header ask for.  Anything missing gets scaled by Windows with a
# nearest-neighbour fallback, which is where icons pick up their fringes.
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
WINDOW_ICON_SIZE = 256

# The artwork is a squircle, not a circular-cornered rectangle, so the mask is
# recovered from the art itself rather than re-drawn from a radius that would
# only approximate it.
_CORNER_LUMA = 36


def _cut_corners(image: Image.Image) -> Image.Image:
    """Replace the opaque corner fill with transparency."""
    luma = image.convert("L")
    # Nothing inside the icon is this dark -- corners are pure black fill, and
    # the multicolour gradient + bubble stay well above this threshold -- so a
    # plain luma cut isolates the wedges exactly.
    inside = luma.point(lambda value: 255 if value >= _CORNER_LUMA else 0)
    # Erode before feathering: the outermost ring is the anti-aliased blend of
    # teal into black, and keeping it would draw a dark outline once the black
    # behind it turns transparent.
    inside = inside.filter(ImageFilter.MinFilter(3))
    alpha = inside.filter(ImageFilter.GaussianBlur(0.7))
    cut = image.copy()
    cut.putalpha(alpha)
    return cut


def build() -> None:
    if not SOURCE.is_file():
        raise SystemExit(f"missing icon source: {SOURCE}")

    with Image.open(SOURCE) as raw:
        master = _cut_corners(raw.convert("RGBA"))

    ICO_PATH.parent.mkdir(parents=True, exist_ok=True)
    PNG_PATH.parent.mkdir(parents=True, exist_ok=True)

    master.resize((WINDOW_ICON_SIZE, WINDOW_ICON_SIZE), Image.LANCZOS).save(
        PNG_PATH, format="PNG", optimize=True
    )
    master.save(ICO_PATH, format="ICO", sizes=[(size, size) for size in ICO_SIZES])

    print(f"wrote {ICO_PATH.relative_to(ROOT)} ({', '.join(map(str, ICO_SIZES))})")
    print(f"wrote {PNG_PATH.relative_to(ROOT)} ({WINDOW_ICON_SIZE}px)")


if __name__ == "__main__":
    sys.exit(build())
