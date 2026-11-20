"""Word-by-word animated caption renderer + 9:16 FFmpeg compositor for Clip Bot.

Draws transparent RGBA PNG overlays with Pillow (so standard FFmpeg without libass works everywhere)
and composites them in a single pass with `-16 LUFS` audio normalization.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import textwrap
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .models import CaptionStyleName, WordToken
from .reframe import CANVAS_H, CANVAS_W, FramingPlan, crop_box

FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)

STYLE_PALETTES: dict[str, dict] = {
    "pop": {"accent": (255, 225, 77, 255), "base": (255, 255, 255, 255), "pill": None, "words_per_page": 3},
    "highlight": {"accent": (61, 240, 107, 255), "base": (255, 255, 255, 255), "pill": None, "words_per_page": 4},
    "boxed": {"accent": (255, 255, 255, 255), "base": (255, 255, 255, 255), "pill": (124, 77, 255, 245), "words_per_page": 3},
    "sweep": {"accent": (56, 189, 248, 255), "base": (245, 245, 245, 255), "pill": None, "words_per_page": 4},
}


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def shift_words(words: Sequence[WordToken], clip_start_ms: int, clip_end_ms: int) -> list[WordToken]:
    """Shift word timestamps relative to `clip_start_ms == 0`."""
    total_ms = max(1, clip_end_ms - clip_start_ms)
    shifted: list[WordToken] = []
    for w in words:
        if w.end_ms <= clip_start_ms or w.start_ms >= clip_end_ms:
            continue
        s = max(0, w.start_ms - clip_start_ms)
        e = min(total_ms, max(s + 20, w.end_ms - clip_start_ms))
        shifted.append(WordToken(text=w.text, start_ms=s, end_ms=e, speaker=w.speaker))
    return shifted


def group_caption_pages(words: Sequence[WordToken], words_per_page: int = 3) -> list[list[WordToken]]:
    """Break clip-relative words into short punchy pages (breaking early on sentence endings or speaker changes)."""
    pages: list[list[WordToken]] = []
    buf: list[WordToken] = []
    for w in words:
        if buf and (w.speaker != buf[-1].speaker or (w.start_ms - buf[-1].end_ms) > 550):
            pages.append(buf)
            buf = []
        buf.append(w)
        if len(buf) >= words_per_page or w.text.rstrip("\"'’)").endswith((".", "?", "!")):
            pages.append(buf)
            buf = []
    if buf:
        pages.append(buf)
    return pages


def _fmt_srt_ts(ms: int) -> str:
    h, rem = divmod(max(0, ms), 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, millis = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"


def _fmt_vtt_ts(ms: int) -> str:
    return _fmt_srt_ts(ms).replace(",", ".")


def build_srt(pages: Sequence[Sequence[WordToken]]) -> str:
    blocks: list[str] = []
    for idx, page in enumerate(pages, 1):
        if not page:
            continue
        text = " ".join(w.text for w in page)
        blocks.append(f"{idx}\n{_fmt_srt_ts(page[0].start_ms)} --> {_fmt_srt_ts(page[-1].end_ms)}\n{text}\n")
    return "\n".join(blocks)


def build_vtt(pages: Sequence[Sequence[WordToken]]) -> str:
    lines = ["WEBVTT", ""]
    for page in pages:
        if not page:
            continue
        text = " ".join(w.text for w in page)
        lines.append(f"{_fmt_vtt_ts(page[0].start_ms)} --> {_fmt_vtt_ts(page[-1].end_ms)}\n{text}\n")
    return "\n".join(lines)


def _wrap_quote_header(quote: str, width: int = 28, max_lines: int = 5) -> list[str]:
    """Wrap verbatim quote header onto at most `max_lines` lines, preferring complete opening sentences."""
    clean = " ".join(quote.split()).strip()
    if not clean:
        return []
    full_lines = textwrap.wrap(clean, width=width)
    if len(full_lines) <= max_lines:
        return full_lines
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    acc = ""
    best: list[str] = []
    for sent in sentences:
        candidate = f"{acc} {sent}".strip() if acc else sent
        wrapped = textwrap.wrap(candidate, width=width)
        if len(wrapped) <= max_lines:
            acc = candidate
            best = wrapped
        else:
            break
    if best:
        return best
    clipped = full_lines[:max_lines]
    clipped[-1] = clipped[-1].rstrip(" ,;:-") + "…"
    return clipped


def _draw_caption_frame(
    page: Sequence[WordToken] | None,
    active_idx: int,
    style_name: CaptionStyleName,
    framing_mode: str,
    quote_header: tuple[str, str, str | None] | None = None,
) -> Image.Image:
    """Render one 1080x1920 RGBA overlay frame for the active word."""
    img = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Optional quote-card top header (preserves classic clip-machine aesthetic + live captions!)
    if framing_mode == "quote_card" and quote_header is not None:
        hashtags, quote, highlight = quote_header
        draw.rectangle([0, 0, CANVAS_W, 500], fill=(0, 0, 0, 255))
        tag_font = _load_font(32)
        q_font = _load_font(46)
        tw = draw.textlength(hashtags, font=tag_font)
        draw.text(((CANVAS_W - tw) / 2, 38), hashtags, font=tag_font, fill=(29, 161, 242, 255))
        wrapped = _wrap_quote_header(quote, width=28, max_lines=5)
        for line_i, line in enumerate(wrapped):
            lw = draw.textlength(line, font=q_font)
            x = (CANVAS_W - lw) / 2
            y = 118 + line_i * 60
            for word in line.split(" "):
                is_hl = bool(highlight and word.strip(",.!?;:\"'…").lower() == highlight.lower())
                fill = (255, 214, 0, 255) if is_hl else (255, 255, 255, 255)
                draw.text((x, y), word, font=q_font, fill=fill)
                x += draw.textlength(word + " ", font=q_font)

    if not page:
        return img

    palette = STYLE_PALETTES.get(style_name, STYLE_PALETTES["pop"])
    font_main = _load_font(76)
    font_pop = _load_font(84 if style_name == "pop" else 76)

    # Safe vertical placement: center divider for split-screen so neither speaker's face is covered; 68% y for full-bleed
    center_y = int(CANVAS_H * (0.50 if framing_mode == "split_screen" else (0.78 if framing_mode == "quote_card" else 0.68)))

    display_words = [w.text.upper() if style_name != "sweep" else w.text for w in page]
    # Wrap onto at most 2 lines if wide
    lines: list[list[tuple[int, str]]] = [[]]
    cur_w = 0.0
    for idx, tok_text in enumerate(display_words):
        w_px = draw.textlength(tok_text + " ", font=font_main)
        if lines[-1] and (cur_w + w_px) > (CANVAS_W - 140):
            lines.append([])
            cur_w = 0.0
        lines[-1].append((idx, tok_text))
        cur_w += w_px

    line_h = 96
    start_y = center_y - (len(lines) * line_h) // 2
    for row_i, row in enumerate(lines):
        row_str = " ".join(txt for _, txt in row)
        row_w = draw.textlength(row_str, font=font_main)
        x = (CANVAS_W - row_w) / 2
        y = start_y + row_i * line_h
        for idx, txt in row:
            is_active = idx == active_idx
            was_spoken = idx <= active_idx
            font = font_pop if is_active else font_main
            word_w = draw.textlength(txt, font=font_main)

            if is_active and palette["pill"] is not None:
                pad_x, pad_y = 16, 10
                draw.rounded_rectangle(
                    [x - pad_x, y - pad_y, x + word_w + pad_x, y + 80 + pad_y],
                    radius=18,
                    fill=palette["pill"],
                )

            if style_name == "sweep":
                fill = palette["accent"] if was_spoken else palette["base"]
            else:
                fill = palette["accent"] if is_active else palette["base"]

            draw.text(
                (x, y - (4 if is_active and style_name == "pop" else 0)),
                txt,
                font=font,
                fill=fill,
                stroke_width=8 if palette["pill"] is None else 3,
                stroke_fill=(0, 0, 0, 240),
            )
            x += draw.textlength(txt + " ", font=font_main)

    return img


def build_caption_concat_track(
    pages: Sequence[Sequence[WordToken]],
    duration_ms: int,
    work_dir: Path,
    style_name: CaptionStyleName,
    framing_mode: str,
    quote_header: tuple[str, str, str | None] | None = None,
) -> Path:
    """Write deduplicated RGBA PNG frames + FFmpeg concat demuxer script covering `0..duration_ms`."""
    work_dir.mkdir(parents=True, exist_ok=True)
    cache: dict[str, Path] = {}

    def save_state(key: str, page: Sequence[WordToken] | None, active_idx: int) -> Path:
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        if digest not in cache:
            png = work_dir / f"cap_{digest}.png"
            _draw_caption_frame(page, active_idx, style_name, framing_mode, quote_header).save(png, "PNG")
            cache[digest] = png
        return cache[digest]

    # Build contiguous timeline intervals (start_ms, end_ms, png_path)
    events: list[tuple[int, int, Path]] = []
    cursor = 0
    blank_png = save_state(f"blank:{framing_mode}:{quote_header}", None, -1)

    for p_idx, page in enumerate(pages):
        if not page:
            continue
        p_start = max(cursor, page[0].start_ms)
        if p_start > cursor:
            events.append((cursor, p_start, blank_png))
        for w_idx, word in enumerate(page):
            w_start = max(p_start if w_idx == 0 else cursor, word.start_ms)
            next_start = page[w_idx + 1].start_ms if w_idx + 1 < len(page) else page[-1].end_ms
            w_end = min(duration_ms, max(w_start + 30, next_start))
            if w_start > cursor:
                # Hold previous word across micro-gap inside same page
                prev_png = events[-1][2] if events else blank_png
                events.append((cursor, w_start, prev_png))
            png = save_state(f"p{p_idx}:w{w_idx}:{style_name}:{framing_mode}:{quote_header}:{word.text}", page, w_idx)
            events.append((w_start, w_end, png))
            cursor = w_end
        if cursor >= duration_ms:
            break

    if cursor < duration_ms:
        events.append((cursor, duration_ms, blank_png))
    if not events:
        events.append((0, max(100, duration_ms), blank_png))

    concat_lines = ["ffconcat version 1.0"]
    for s_ms, e_ms, png in events:
        dur_s = max(0.02, (e_ms - s_ms) / 1000.0)
        concat_lines.append(f"file '{png.name}'")
        concat_lines.append(f"duration {dur_s:.4f}")
    # Repeat final frame per FFmpeg concat demuxer spec
    concat_lines.append(f"file '{events[-1][2].name}'")
    concat_file = work_dir / "captions.ffconcat"
    concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
    return concat_file


def render_clip_mp4(
    source_path: Path,
    start_ms: int,
    end_ms: int,
    src_width: int,
    src_height: int,
    words: Sequence[WordToken],
    framing: FramingPlan,
    caption_style: CaptionStyleName,
    out_mp4: Path,
    work_dir: Path,
    quote_header: tuple[str, str, str | None] | None = None,
) -> tuple[Path, Path, Path]:
    """Render a 1080x1920 H.264/AAC MP4 clip + .srt + .vtt sidecars."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    duration_ms = max(200, end_ms - start_ms)
    shifted = shift_words(words, start_ms, end_ms)
    wpp = STYLE_PALETTES.get(caption_style, STYLE_PALETTES["pop"])["words_per_page"]
    pages = group_caption_pages(shifted, words_per_page=wpp)
    concat_track = build_caption_concat_track(pages, duration_ms, work_dir / "caps", caption_style, framing.mode, quote_header)

    srt_path = out_mp4.with_suffix(".srt")
    vtt_path = out_mp4.with_suffix(".vtt")
    srt_path.write_text(build_srt(pages), encoding="utf-8")
    vtt_path.write_text(build_vtt(pages), encoding="utf-8")

    dur_s = duration_ms / 1000.0
    if framing.mode == "split_screen":
        half_h = CANVAS_H // 2  # 960
        tw, th, tx, ty = crop_box(src_width, src_height, CANVAS_W, half_h, framing.primary_center_x)
        bw, bh, bx, by = crop_box(src_width, src_height, CANVAS_W, half_h, framing.secondary_center_x or 0.73)
        base_v = (
            f"[0:v]fps=30,split=2[vtop_in][vbot_in];"
            f"[vtop_in]crop={tw}:{th}:{tx}:{ty},scale={CANVAS_W}:{half_h}:flags=lanczos,setsar=1[vtop];"
            f"[vbot_in]crop={bw}:{bh}:{bx}:{by},scale={CANVAS_W}:{half_h}:flags=lanczos,setsar=1[vbot];"
            f"[vtop][vbot]vstack=inputs=2,"
            f"drawbox=x=0:y={half_h - 2}:w={CANVAS_W}:h=4:color=black@0.85:t=fill[vbase]"
        )
    elif framing.mode == "quote_card":
        base_v = (
            f"color=c=black:s={CANVAS_W}x{CANVAS_H}:r=30:d={dur_s:.3f}[bg];"
            f"[0:v]fps=30,scale={CANVAS_W}:800:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad=ceil(iw/2)*2:ceil(ih/2)*2,setsar=1[vid];"
            f"[bg][vid]overlay=(W-w)/2:520:shortest=1[vbase]"
        )
    else:
        cw, ch, cx, cy = crop_box(src_width, src_height, CANVAS_W, CANVAS_H, framing.primary_center_x)
        base_v = f"[0:v]fps=30,crop={cw}:{ch}:{cx}:{cy},scale={CANVAS_W}:{CANVAS_H}:flags=lanczos,setsar=1[vbase]"

    filter_complex = (
        f"{base_v};"
        f"[1:v]format=rgba[cap];"
        f"[vbase][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[vout];"
        f"[0:a]aresample=44100,loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
    )

    tmp_mp4 = out_mp4.with_suffix(".partial.mp4")
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-ss",
        f"{start_ms / 1000.0:.3f}",
        "-t",
        f"{dur_s:.3f}",
        "-i",
        str(source_path),
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_track),
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-r",
        "30",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-t",
        f"{dur_s:.3f}",
        "-movflags",
        "+faststart",
        str(tmp_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg clip render failed: {proc.stderr[-1200:]}")
    tmp_mp4.replace(out_mp4)
    return out_mp4, srt_path, vtt_path
