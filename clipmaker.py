#!/usr/bin/env python3
"""Build a vertical quote-clip video from a YouTube interview URL.

Pipeline: download the requested time range with yt-dlp, render a hashtag
bar + quote box as a PNG overlay with Pillow, then composite with ffmpeg
onto a 1080x1920 canvas.
"""

from __future__ import annotations

import argparse
import math
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from clipbot.netguard import sanitize_error_message, validate_and_pin_url

CANVAS_W = 1080
CANVAS_H = 1920
VIDEO_Y = 520
FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
)
FONT_BOLD = FONT_CANDIDATES[0]

HASHTAG_COLOR = (29, 161, 242, 255)   # Twitter blue
QUOTE_COLOR = (255, 255, 255, 255)
HIGHLIGHT_COLOR = (255, 214, 0, 255)  # yellow


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def run(cmd: list[str], timeout: int = 300) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"command failed ({cmd[0]}): {sanitize_error_message(proc.stderr[-600:])}")


def parse_time(t: str) -> float:
    raw = (t or "").strip()
    if not raw or raw.startswith("-") or ":" in raw and len(raw.split(":")) > 3:
        raise ValueError(f"invalid timestamp format: {t!r}")
    try:
        if ":" in raw:
            parts_str = raw.split(":")
            if len(parts_str) == 2:
                m_s, s_s = parts_str
                if not re.fullmatch(r"\d+", m_s) or not re.fullmatch(r"[0-5]?\d(?:\.\d+)?", s_s):
                    raise ValueError(f"invalid MM:SS timestamp: {t!r}")
                total = int(m_s) * 60 + float(s_s)
            else:
                h_s, m_s, s_s = parts_str
                if (
                    not re.fullmatch(r"\d+", h_s)
                    or not re.fullmatch(r"[0-5]?\d", m_s)
                    or not re.fullmatch(r"[0-5]?\d(?:\.\d+)?", s_s)
                ):
                    raise ValueError(f"invalid HH:MM:SS timestamp: {t!r}")
                total = int(h_s) * 3600 + int(m_s) * 60 + float(s_s)
        else:
            if not re.fullmatch(r"\d+(?:\.\d+)?", raw):
                raise ValueError(f"invalid seconds timestamp: {t!r}")
            total = float(raw)
    except OverflowError as exc:
        raise ValueError(f"timestamp must be finite and non-negative: {t!r}") from exc
    if not math.isfinite(total) or total < 0:
        raise ValueError(f"timestamp must be finite and non-negative: {t!r}")
    return total


def download_clip(url: str, start: str, end: str, out_path: str | Path) -> None:
    validate_and_pin_url(url, allow_http=True, allow_loopback=False)
    start_s = parse_time(start)
    end_s = parse_time(end)
    if end_s <= start_s:
        raise ValueError("end timestamp must be after start timestamp")
    section = f"*{start.strip()}-{end.strip()}"
    run([
        "yt-dlp",
        "--no-playlist",
        "--socket-timeout", "30",
        "--max-filesize", "2G",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/ba/b",
        "--download-sections", section,
        "--force-keyframes-at-cuts",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        "--",
        url,
    ])


def draw_centered_line(draw: ImageDraw.ImageDraw, text: str, y: int, font, canvas_w: int, fill) -> None:
    w = draw.textlength(text, font=font)
    draw.text(((canvas_w - w) / 2, y), text, font=font, fill=fill)


def draw_wrapped_quote(
    draw: ImageDraw.ImageDraw,
    quote: str,
    highlight: str | None,
    y: int,
    font,
    canvas_w: int,
    line_h: int,
    width_chars: int = 26,
) -> None:
    lines = textwrap.wrap(quote, width=width_chars)
    for i, line in enumerate(lines):
        line_y = y + i * line_h
        words = line.split(" ")
        total_w = draw.textlength(line, font=font)
        x = (canvas_w - total_w) / 2
        for word in words:
            color = HIGHLIGHT_COLOR if highlight and word.strip(",.\"'").upper() == highlight.upper() else QUOTE_COLOR
            draw.text((x, line_y), word, font=font, fill=color)
            x += draw.textlength(word + " ", font=font)


def build_overlay(hashtags: str, quote: str, highlight: str | None, out_path: str | Path) -> None:
    img = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, CANVAS_W, VIDEO_Y], fill=(0, 0, 0, 255))

    hashtag_font = _load_font(34)
    quote_font = _load_font(50)

    draw_centered_line(draw, hashtags, 40, hashtag_font, CANVAS_W, HASHTAG_COLOR)
    draw_wrapped_quote(draw, quote, highlight, 150, quote_font, CANVAS_W, line_h=64)

    img.save(out_path)


def build_video(trimmed: str | Path, hashtags: str, quote: str, highlight: str | None, output: str | Path) -> None:
    with tempfile.TemporaryDirectory() as td:
        overlay_png = Path(td) / "overlay.png"
        build_overlay(hashtags, quote, highlight, overlay_png)

        filter_complex = (
            f"color=c=black:s={CANVAS_W}x{CANVAS_H}[bg];"
            f"[0:v]scale={CANVAS_W}:-2[vid];"
            f"[bg][vid]overlay=(W-w)/2:{VIDEO_Y}:shortest=1[stage];"
            f"[stage][1:v]overlay=0:0[out]"
        )
        run([
            "ffmpeg", "-y", "-i", str(trimmed), "-i", str(overlay_png),
            "-filter_complex", filter_complex, "-map", "[out]", "-map", "0:a?",
            "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
            "-c:a", "aac", "-shortest", str(output),
        ])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", required=True)
    ap.add_argument("--start", required=True, help="e.g. 0:12")
    ap.add_argument("--end", required=True, help="e.g. 0:33")
    ap.add_argument("--hashtags", required=True)
    ap.add_argument("--quote", required=True)
    ap.add_argument("--highlight", default=None, help="single word in the quote to render in yellow")
    ap.add_argument("--output", required=True)
    args = ap.parse_args()

    try:
        start, end = parse_time(args.start), parse_time(args.end)
        if end <= start:
            sys.exit("end must be after start")

        with tempfile.TemporaryDirectory() as td:
            trimmed = Path(td) / "trimmed.mp4"
            download_clip(args.url, args.start, args.end, trimmed)
            build_video(trimmed, args.hashtags, args.quote, args.highlight, args.output)
    except Exception as exc:  # noqa: BLE001
        sys.exit(f"error: {sanitize_error_message(exc)}")

    print(f"done: {args.output}")


if __name__ == "__main__":
    main()
