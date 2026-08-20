#!/usr/bin/env python3
"""Build a vertical quote-clip video from a YouTube interview URL.

Pipeline: download the requested time range with yt-dlp, render a hashtag
bar + quote box as a PNG overlay with Pillow, then composite with ffmpeg
onto a 1080x1920 canvas.
"""
import argparse
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

CANVAS_W = 1080
CANVAS_H = 1920
VIDEO_Y = 520
FONT_BOLD = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"

HASHTAG_COLOR = (29, 161, 242, 255)   # Twitter blue
QUOTE_COLOR = (255, 255, 255, 255)
HIGHLIGHT_COLOR = (255, 214, 0, 255)  # yellow


def run(cmd):
    subprocess.run(cmd, check=True)


def parse_time(t):
    parts = [float(p) for p in t.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts
    return h * 3600 + m * 60 + s


def download_clip(url, start, end, out_path):
    section = f"*{start}-{end}"
    run([
        "yt-dlp",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]",
        "--download-sections", section,
        "--force-keyframes-at-cuts",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        url,
    ])


def draw_centered_line(draw, text, y, font, canvas_w, fill):
    w = draw.textlength(text, font=font)
    draw.text(((canvas_w - w) / 2, y), text, font=font, fill=fill)


def draw_wrapped_quote(draw, quote, highlight, y, font, canvas_w, line_h, width_chars=26):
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


def build_overlay(hashtags, quote, highlight, out_path):
    img = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, CANVAS_W, VIDEO_Y], fill=(0, 0, 0, 255))

    hashtag_font = ImageFont.truetype(FONT_BOLD, 34)
    quote_font = ImageFont.truetype(FONT_BOLD, 50)

    draw_centered_line(draw, hashtags, 40, hashtag_font, CANVAS_W, HASHTAG_COLOR)
    draw_wrapped_quote(draw, quote, highlight, 150, quote_font, CANVAS_W, line_h=64)

    img.save(out_path)


def build_video(trimmed, hashtags, quote, highlight, output):
    with tempfile.TemporaryDirectory() as td:
        overlay_png = Path(td) / "overlay.png"
        build_overlay(hashtags, quote, highlight, overlay_png)

        filter_complex = (
            f"color=c=black:s={CANVAS_W}x{CANVAS_H}[bg];"
            f"[0:v]scale={CANVAS_W}:-2[vid];"
            f"[bg][vid]overlay=(W-w)/2:{VIDEO_Y}[stage];"
            f"[stage][1:v]overlay=0:0[out]"
        )
        run([
            "ffmpeg", "-y", "-i", str(trimmed), "-i", str(overlay_png),
            "-filter_complex", filter_complex, "-map", "[out]", "-map", "0:a?",
            "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
            "-c:a", "aac", "-shortest", str(output),
        ])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", required=True)
    ap.add_argument("--start", required=True, help="e.g. 0:12")
    ap.add_argument("--end", required=True, help="e.g. 0:33")
    ap.add_argument("--hashtags", required=True)
    ap.add_argument("--quote", required=True)
    ap.add_argument("--highlight", default=None, help="single word in the quote to render in yellow")
    ap.add_argument("--output", required=True)
    args = ap.parse_args()

    start, end = parse_time(args.start), parse_time(args.end)
    if end <= start:
        sys.exit("end must be after start")

    with tempfile.TemporaryDirectory() as td:
        trimmed = Path(td) / "trimmed.mp4"
        download_clip(args.url, args.start, args.end, trimmed)
        build_video(trimmed, args.hashtags, args.quote, args.highlight, args.output)

    print(f"done: {args.output}")


if __name__ == "__main__":
    main()
