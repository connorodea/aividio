"""Font resolver. Looks in ./fonts first, then a small set of common system locations."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

REPO_FONTS = Path(__file__).resolve().parent.parent / "fonts"

SYSTEM_FONT_CANDIDATES = {
    "regular": [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "C:\\Windows\\Fonts\\arial.ttf",
    ],
    "bold": [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNSDisplay.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
    ],
    "black": [
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
    ],
}

# Repo font preferences — drop your own TTF/OTF files into ./fonts to override.
REPO_FONT_NAMES = {
    "regular": ["Inter-Regular.ttf", "Inter-Regular.otf"],
    "bold": ["Inter-Bold.ttf", "Inter-Bold.otf", "Inter-SemiBold.ttf"],
    "black": ["Inter-Black.ttf", "Inter-Black.otf", "Inter-ExtraBold.ttf"],
}


def _find_font_path(weight: str) -> Path | None:
    for name in REPO_FONT_NAMES.get(weight, []):
        candidate = REPO_FONTS / name
        if candidate.exists():
            return candidate
    for path in SYSTEM_FONT_CANDIDATES.get(weight, []):
        if Path(path).exists():
            return Path(path)
    return None


@lru_cache(maxsize=64)
def load(weight: str, size: int) -> ImageFont.FreeTypeFont:
    path = _find_font_path(weight)
    if path is None:
        # Last-resort PIL default — bitmap, no size scaling but won't crash.
        return ImageFont.load_default()
    return ImageFont.truetype(str(path), size=size)
