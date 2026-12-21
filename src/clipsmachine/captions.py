"""Render caption cues to transparent PNGs.

This build of ffmpeg has no libass/freetype, so we cannot use the ``subtitles``
or ``drawtext`` filters. Instead we draw each caption with Pillow and composite
the PNGs with ffmpeg's always-available ``overlay`` filter. Portable to any
ffmpeg build.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont

_FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial.ttf",
]


@dataclass
class Overlay:
    png: str
    start: float
    end: float


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _wrap(draw, text, font, max_width):
    words = text.split()
    lines, line = [], ""
    for w in words:
        trial = f"{line} {w}".strip()
        if draw.textlength(trial, font=font) <= max_width or not line:
            line = trial
        else:
            lines.append(line)
            line = w
    if line:
        lines.append(line)
    return lines


def render_cue(text: str, video_w: int, font_size: int, out_png: str) -> None:
    """Draw one caption (white text, black outline) onto a transparent PNG
    sized to the video width."""
    margin = int(video_w * 0.06)
    box_w = video_w - 2 * margin
    stroke = max(2, font_size // 12)

    probe = Image.new("RGBA", (10, 10))
    draw = ImageDraw.Draw(probe)
    font = _load_font(font_size)

    lines = _wrap(draw, text.upper(), font, box_w)
    ascent, descent = font.getmetrics()
    line_h = ascent + descent + int(font_size * 0.2)
    img_h = line_h * len(lines) + 2 * stroke + 8

    img = Image.new("RGBA", (video_w, img_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = stroke
    for ln in lines:
        w = d.textlength(ln, font=font)
        x = (video_w - w) / 2
        d.text((x, y), ln, font=font, fill=(255, 255, 255, 255), stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        y += line_h
    img.save(out_png)


def render_overlays(cues, video_w: int, out_dir: str, font_size: int = 52) -> list[Overlay]:
    """Render every cue to a PNG. cues: list of (start, end, text)."""
    os.makedirs(out_dir, exist_ok=True)
    overlays: list[Overlay] = []
    for i, (start, end, text) in enumerate(cues):
        png = os.path.join(out_dir, f"cue_{i:03d}.png")
        render_cue(text, video_w, font_size, png)
        overlays.append(Overlay(png, start, end))
    return overlays


def _layout_lines(draw, words, font, max_width):
    """Greedy word-wrap. Returns list of lines, each a list of (word, index)."""
    lines, line = [], []
    for i, w in enumerate(words):
        trial = " ".join([x[0] for x in line] + [w])
        if line and draw.textlength(trial, font=font) > max_width:
            lines.append(line)
            line = []
        line.append((w, i))
    if line:
        lines.append(line)
    return lines


def render_word_png(words, active_idx, video_w, font_size, out_png, highlight=(57, 255, 20)):
    """Draw a phrase with the active word highlighted (karaoke style)."""
    margin = int(video_w * 0.06)
    box_w = video_w - 2 * margin
    stroke = max(2, font_size // 10)

    font = _load_font(font_size)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    lines = _layout_lines(probe, words, font, box_w)

    ascent, descent = font.getmetrics()
    line_h = ascent + descent + int(font_size * 0.25)
    space_w = probe.textlength(" ", font=font)
    img_h = line_h * len(lines) + 2 * stroke + 10

    img = Image.new("RGBA", (video_w, img_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = stroke
    for line in lines:
        line_w = sum(d.textlength(w, font=font) for w, _ in line) + space_w * (len(line) - 1)
        x = (video_w - line_w) / 2
        for word, idx in line:
            fill = highlight if idx == active_idx else (255, 255, 255, 255)
            d.text((x, y), word, font=font, fill=fill, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            x += d.textlength(word, font=font) + space_w
        y += line_h
    img.save(out_png)


def render_word_overlays(
    groups, video_w: int, out_dir: str, font_size: int = 60, highlight=(57, 255, 20)
) -> list[Overlay]:
    """Animated captions: one PNG per word, the whole phrase shown with the
    current word highlighted, timed so the highlight advances as it is spoken.

    groups: list of groups; each group is a list of (start, end, text) words.
    """
    os.makedirs(out_dir, exist_ok=True)
    overlays: list[Overlay] = []
    n = 0
    for group in groups:
        texts = [w[2] for w in group]
        for i, (ws, we, _) in enumerate(group):
            png = os.path.join(out_dir, f"word_{n:04d}.png")
            render_word_png(texts, i, video_w, font_size, png, highlight)
            # Hold each word until the next begins, so there are no gaps mid-phrase.
            end = group[i + 1][0] if i + 1 < len(group) else we
            overlays.append(Overlay(png, ws, max(end, ws + 0.05)))
            n += 1
    return overlays
