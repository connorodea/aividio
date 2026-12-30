#!/usr/bin/env python3
"""
thumbnail_gen — render a 1280x720 YouTube thumbnail from a script + channel config.

A text-based thumbnail (the video title set over the channel's palette via
ImageMagick) — the same offline approach as video_assemble's end card. The
default path needs no network and always produces something uploadable.

`--background` composites the title over a generated image instead of the flat
palette. The image comes from `thumbnail_variants.py`; the *type* stays here, on
purpose. The locked-palette guardrail exists so every video in a channel looks
like one show, and a generative model asked for on-brand type will drift. So the
palette is requested in the generation prompt (a hint) and the typography is
enforced here (code). Never move the text into the prompt.

Input:  scripts/<slug>/<base>.json   (uses `title`, falls back to `thumbnail_concept`)
Output: thumbnails/<slug>/<base>.jpg (1280x720, JPEG)

Usage:
    ./thumbnail_gen.py scripts/jung-wisdom/<base>.json --config channels/jung-wisdom/config.yml
    ./thumbnail_gen.py <script.json> --config <config.yml> \
        --background thumbnails/jung-wisdom/variants/<base>_1.jpg
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

MAGICK = shutil.which("magick") or shutil.which("convert") or "magick"
ROOT = Path(__file__).parent

TW, TH = 1280, 720   # YouTube thumbnail spec


def find_font() -> Path:
    fonts = ROOT / "assets" / "fonts"
    for name in ("Inter-Bold.ttf", "Montserrat-Bold.ttf", "Inter-Regular.ttf"):
        p = fonts / name
        if p.exists():
            return p
    return Path("/System/Library/Fonts/Helvetica.ttc")


SCRIM_PERCENT = 45     # how far a generated plate is pulled toward the palette base

# Relative luminance below which text will not read on a dark canvas. The
# jung-wisdom palette is entirely dark — its lightest entry is #5a4a3a — so
# without this the title renders dark brown on near-black.
MIN_TEXT_LUMINANCE = 0.45
FALLBACK_TEXT = "#f0ece4"


def luminance(hex_color: str) -> float:
    """Perceived brightness of a ``#rrggbb`` colour, 0.0-1.0.

    Rec. 601 weights — good enough to answer "will text in this colour read",
    which is the only question asked of it.
    """
    value = (hex_color or "").lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        return 0.0
    try:
        r, g, b = (int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except ValueError:
        return 0.0
    return 0.299 * r + 0.587 * g + 0.114 * b


def text_color(palette: list[str]) -> str:
    """The palette's most legible colour for title text, or a near-white.

    Prefers staying inside the channel's locked palette — that is the whole
    point of locking it — but a thumbnail nobody can read is worse than one
    slightly off-palette, so a palette with no light entry gets a near-white.
    """
    candidates = [c for c in (palette or []) if isinstance(c, str)]
    if not candidates:
        return FALLBACK_TEXT
    best = max(candidates, key=luminance)
    return best if luminance(best) >= MIN_TEXT_LUMINANCE else FALLBACK_TEXT


def background_args(palette: list[str], background: Path | None) -> list[str]:
    """The ImageMagick arguments that lay down the canvas.

    With ``--background`` the image is resized and centre-cropped to the exact
    thumbnail spec (``^`` fills rather than fits, so a 3:2 or 1:1 generation
    still covers the frame) and then pulled toward the palette base with
    ``-colorize``.

    ``-colorize`` rather than a composited scrim: the first attempt used
    ``-compose over`` with ``compose:args=55``, and ``compose:args`` has no
    effect on ``over`` — the solid fill simply painted over the image and the
    generated background vanished entirely. Dimensions were still correct and
    every test passed, which is why this was found by looking at the JPEG.
    """
    bg = palette[0] if palette else "#0a0a14"
    if background is None:
        return ["-size", f"{TW}x{TH}", f"xc:{bg}",
                # soft radial glow for depth
                "(", "-size", f"{TW}x{TH}",
                     "radial-gradient:rgba(255,255,255,0.14)-rgba(0,0,0,0)", ")",
                "-compose", "over", "-composite"]
    return [str(background),
            "-resize", f"{TW}x{TH}^", "-gravity", "center",
            "-extent", f"{TW}x{TH}",
            # Tint toward the channel base: darkens for legibility and drags a
            # generated plate onto the locked palette at the same time.
            "-fill", bg, "-colorize", f"{SCRIM_PERCENT}%"]


def render_thumbnail(title: str, channel_name: str, palette: list[str], out: Path,
                     background: Path | None = None) -> None:
    """Compose a 1280x720 thumbnail: canvas + wrapped title + channel footer."""
    accent = text_color(palette)
    font = find_font()
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            MAGICK,
            *background_args(palette, background),
            # title, auto word-wrapped into a centered box via caption:
            "(", "-background", "none", "-fill", accent, "-font", str(font),
                 "-size", f"{int(TW * 0.82)}x{int(TH * 0.62)}", "-gravity", "center",
                 f"caption:{title}", ")",
            "-gravity", "center", "-composite",
            # channel name footer
            "-font", str(font), "-pointsize", "34",
            "-fill", "rgba(255,255,255,0.6)", "-gravity", "south",
            "-annotate", "+0+44", channel_name,
            "-quality", "90",
            str(out),
        ],
        check=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("script_json", type=Path)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("thumbnails"))
    ap.add_argument("--title", type=str, default=None, help="Override the title text")
    ap.add_argument("--background", type=Path, default=None,
                    help="Composite over this image (from ./thumbnail_variants.py) "
                         "instead of the flat palette")
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    script = json.loads(args.script_json.read_text())

    slug = channel["channel"]["slug"]
    channel_name = channel["channel"].get("name", "")
    palette = channel.get("visuals", {}).get("palette_hex", [])
    title = args.title or script.get("title") or script.get("thumbnail_concept") or "Untitled"

    if args.background and not args.background.exists():
        print(f"!! --background {args.background} does not exist; falling back to "
              "the flat palette", file=sys.stderr)
        args.background = None

    out = args.out / slug / f"{args.script_json.stem}.jpg"
    render_thumbnail(title, channel_name, palette, out, args.background)
    source = "generated background" if args.background else "flat palette"
    print(f"Thumbnail → {out}  ({TW}x{TH}, {source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
