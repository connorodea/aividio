#!/usr/bin/env python3
"""Wrap a scene body (SVG fragment) with a style kit's defs and render to PNG.

  python3 factory/build_svg.py <scene.svgfrag> <out.png> [--style stickfigure] [--aspect 16:9|9:16]

Canvas: 1920x1080 for 16:9, 1080x1920 for 9:16. Styles live in styles/<name>/kit_defs.svg.
"""

import argparse
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent
ap = argparse.ArgumentParser()
ap.add_argument("frag")
ap.add_argument("out")
ap.add_argument("--style", default="stickfigure")
ap.add_argument("--aspect", default="16:9", choices=["16:9", "9:16"])
a = ap.parse_args()
W, H = (1920, 1080) if a.aspect == "16:9" else (1080, 1920)
kit = re.sub(r"<!--.*?-->", "", (ROOT / "styles" / a.style / "kit_defs.svg").read_text(), flags=re.S)
body = pathlib.Path(a.frag).read_text()
svg = (
    f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{W}" height="{H}" '
    f'viewBox="0 0 {W} {H}">{kit}{body}</svg>'
)
full = pathlib.Path(a.out).with_suffix(".full.svg")
full.write_text(svg)
subprocess.run(["rsvg-convert", "-w", str(W), "-h", str(H), "-b", "white", "-o", a.out, str(full)], check=True)
