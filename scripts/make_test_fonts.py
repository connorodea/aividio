"""Build the tiny original test fonts in tests/fixtures/fonts (TTF and OTF). Each glyph is a block with a notch,
so text drawn with them looks clearly different from the bundled DejaVu font. Run once with fontTools:

    uv run --with fonttools python scripts/make_test_fonts.py
"""

import string
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "fonts"
CHARS = string.ascii_letters + string.digits + "!?.,'-:;$%&"
NAME = {"familyName": "VS Test Blocks", "styleName": "Regular", "copyright": "Original test font, public domain"}


def draw(pen, width: int, notch: int) -> None:
    pen.moveTo((40, 0))
    pen.lineTo((40, 700))
    pen.lineTo((width - 40, 700))
    pen.lineTo((width - 40, 0))
    pen.closePath()
    pen.moveTo((120, 120 + notch))
    pen.lineTo((width - 120, 120 + notch))
    pen.lineTo((width - 120, 220 + notch))
    pen.lineTo((120, 220 + notch))
    pen.closePath()


def build(cff: bool) -> Path:
    names = [".notdef", "space", *[f"g{ord(c)}" for c in CHARS]]
    fb = FontBuilder(1000, isTTF=not cff)
    fb.setupGlyphOrder(names)
    fb.setupCharacterMap({32: "space", **{ord(c): f"g{ord(c)}" for c in CHARS}})
    metrics = {".notdef": (500, 0), "space": (300, 0)}
    widths = {f"g{ord(c)}": 420 + (ord(c) % 7) * 60 for c in CHARS}
    metrics.update({n: (w, 40) for n, w in widths.items()})
    if cff:
        charstrings = {}
        for n in names:
            pen = T2CharStringPen(metrics[n][0], None)
            if n in widths:
                draw(pen, widths[n], (int(n[1:]) % 5) * 60)
            charstrings[n] = pen.getCharString()
        fb.setupCFF("VSTestBlocks-Regular", {"FullName": "VS Test Blocks"}, charstrings, {})
    else:
        glyphs = {}
        for n in names:
            pen = TTGlyphPen(None)
            if n in widths:
                draw(pen, widths[n], (int(n[1:]) % 5) * 60)
            glyphs[n] = pen.glyph()
        fb.setupGlyf(glyphs)
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable(NAME)
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    fb.setupPost()
    out = OUT / ("VSTestBlocks.otf" if cff else "VSTestBlocks.ttf")
    OUT.mkdir(parents=True, exist_ok=True)
    fb.save(str(out))
    return out


if __name__ == "__main__":
    for cff in (False, True):
        print(build(cff))
