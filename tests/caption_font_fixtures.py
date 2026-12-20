"""Original test fonts (scripts/make_test_fonts.py): block glyphs that look nothing like DejaVu."""

import shutil
from pathlib import Path

FONTS = Path(__file__).resolve().parent / "fixtures" / "fonts"
TTF = FONTS / "VSTestBlocks.ttf"
OTF = FONTS / "VSTestBlocks.otf"


def small_font(tmp_path: Path, kind: str = "ttf") -> Path:
    out = tmp_path / f"blocks.{kind}"
    shutil.copyfile(TTF if kind == "ttf" else OTF, out)
    return out
