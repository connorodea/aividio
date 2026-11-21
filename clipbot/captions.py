"""Word-by-word animated caption renderer + 9:16 FFmpeg compositor for Clip Bot.

Draws transparent RGBA PNG overlays with Pillow (so standard FFmpeg without libass works everywhere)
and composites them in a single pass with `-16 LUFS` audio normalization.
"""

from __future__ import annotations

import hashlib
import subprocess
import textwrap
import uuid
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .models import CaptionStyleName, WordToken
from .moments import split_text_sentences
from .netguard import sanitize_error_message
from .reframe import CANVAS_H, CANVAS_W, FramingPlan, crop_box

FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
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
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def shift_words(words: Sequence[WordToken], clip_start_ms: int, clip_end_ms: int) -> list[WordToken]:
    """Shift word timestamps relative to `clip_start_ms == 0`."""
    total_ms = max(1, clip_end_ms - clip_start_ms)
    shifted: list[WordToken] = []
    for w in words:
        if w.end_ms <= clip_start_ms or w.start_ms >= clip_end_ms:
            continue
        s = max(0, w.start_ms - clip_start_ms)
        e = min(total_ms, max(s + 1, w.end_ms - clip_start_ms))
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
    sentences = split_text_sentences(clean)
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


def _split_long_token(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_w: float) -> list[str]:
    if draw.textlength(text, font=font) <= max_w or len(text) <= 2:
        return [text]
    parts: list[str] = []
    cur = ""
    for ch in text:
        cand = cur + ch
        if cur and draw.textlength(cand, font=font) > max_w:
            parts.append(cur)
            cur = ch
        else:
            cur = cand
    if cur:
        parts.append(cur)
    return parts


def _wrap_tokens_by_width(
    draw: ImageDraw.ImageDraw,
    tokens: Sequence[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_w: float,
    *,
    allow_split: bool,
) -> list[list[str]] | None:
    expanded: list[str] = []
    for tok in tokens:
        if draw.textlength(tok, font=font) > max_w:
            if not allow_split:
                return None
            expanded.extend(_split_long_token(draw, tok, font, max_w))
        else:
            expanded.append(tok)
    if not expanded:
        return []
    lines: list[list[str]] = [[]]
    cur_w = 0.0
    space_w = draw.textlength(" ", font=font)
    for tok in expanded:
        tok_w = draw.textlength(tok, font=font)
        add_w = (space_w if lines[-1] else 0.0) + tok_w
        if lines[-1] and (cur_w + add_w) > max_w:
            lines.append([tok])
            cur_w = tok_w
        else:
            lines[-1].append(tok)
            cur_w += add_w
    return lines


def _layout_quote_header(
    draw: ImageDraw.ImageDraw,
    quote: str,
    max_w: float,
    max_lines: int = 5,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, int, list[list[str]]]:
    clean = " ".join(quote.split()).strip()
    if not clean:
        return _load_font(46), 46, []
    tokens = clean.split(" ")

    for size in (46, 38, 30, 22):
        font = _load_font(size)
        lines = _wrap_tokens_by_width(draw, tokens, font, max_w, allow_split=(size == 22))
        if lines is not None and len(lines) <= max_lines:
            return font, size, lines

    sentences = split_text_sentences(clean)
    for size in (46, 38, 30, 22):
        font = _load_font(size)
        acc_tokens: list[str] = []
        best_lines: list[list[str]] | None = None
        for sent in sentences:
            cand_tokens = acc_tokens + sent.split(" ")
            lines = _wrap_tokens_by_width(draw, cand_tokens, font, max_w, allow_split=(size == 22))
            if lines is not None and len(lines) <= max_lines:
                acc_tokens = cand_tokens
                best_lines = lines
            else:
                break
        if best_lines:
            return font, size, best_lines

    font = _load_font(22)
    lines = _wrap_tokens_by_width(draw, tokens, font, max_w, allow_split=True) or [[]]
    clipped = [list(row) for row in lines[:max_lines]]
    if clipped and clipped[-1]:
        last_row = clipped[-1]
        last_row[-1] = last_row[-1].rstrip(" ,;:-") + "…"
        while len(last_row) > 1 and draw.textlength(" ".join(last_row), font=font) > max_w:
            last_row.pop()
        if draw.textlength(last_row[-1], font=font) > max_w:
            parts = _split_long_token(draw, last_row[-1], font, max(20.0, max_w - draw.textlength("…", font=font)))
            last_row[-1] = (parts[0] if parts else "") + "…"
    return font, 22, clipped


def _layout_caption_lines(
    draw: ImageDraw.ImageDraw,
    display_words: Sequence[str],
    active_idx: int,
    style_name: CaptionStyleName,
    max_w: float,
) -> tuple[
    ImageFont.FreeTypeFont | ImageFont.ImageFont,
    ImageFont.FreeTypeFont | ImageFont.ImageFont,
    int,
    list[list[tuple[int, str]]],
]:
    for base_size in (76, 64, 54, 46, 38, 30, 22):
        font_main = _load_font(base_size)
        pop_size = round(base_size * (84 / 76)) if style_name == "pop" else base_size
        font_pop = _load_font(pop_size)

        expanded: list[tuple[int, str]] = []
        for idx, tok_text in enumerate(display_words):
            font = font_pop if idx == active_idx else font_main
            if base_size > 22 and draw.textlength(tok_text, font=font) > max_w:
                expanded = []
                break
            chunks = _split_long_token(draw, tok_text, font, max_w) if base_size == 22 else [tok_text]
            for c in chunks:
                expanded.append((idx, c))

        if not expanded:
            continue

        lines: list[list[tuple[int, str]]] = [[]]
        cur_w = 0.0
        fits = True
        for idx, tok_text in expanded:
            font = font_pop if idx == active_idx else font_main
            space_px = draw.textlength(" ", font=font) if lines[-1] else 0.0
            tok_px = draw.textlength(tok_text, font=font)
            if lines[-1] and (cur_w + space_px + tok_px) > max_w:
                lines.append([(idx, tok_text)])
                cur_w = tok_px
            else:
                lines[-1].append((idx, tok_text))
                cur_w += space_px + tok_px
            if cur_w > max_w:
                fits = False
                break

        if fits or base_size == 22:
            line_h = max(32, round(base_size * 1.26))
            return font_main, font_pop, line_h, lines

    font_main = _load_font(22)
    return font_main, font_main, 32, [[(i, w) for i, w in enumerate(display_words)]]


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

    max_w = float(CANVAS_W - 140)
    if framing_mode == "quote_card" and quote_header is not None:
        hashtags, quote, highlight = quote_header
        draw.rectangle([0, 0, CANVAS_W, 500], fill=(0, 0, 0, 255))
        tag_font = _load_font(32)
        for t_size in (32, 28, 24, 20):
            tag_font = _load_font(t_size)
            if draw.textlength(hashtags, font=tag_font) <= max_w:
                break
        tag_text = hashtags
        if draw.textlength(tag_text, font=tag_font) > max_w:
            parts = _split_long_token(draw, tag_text, tag_font, max(20.0, max_w - draw.textlength("…", font=tag_font)))
            tag_text = (parts[0] if parts else "") + "…"
        tw = draw.textlength(tag_text, font=tag_font)
        draw.text((max(70.0, (CANVAS_W - tw) / 2.0), 38), tag_text, font=tag_font, fill=(29, 161, 242, 255))
        q_font, q_size, wrapped_rows = _layout_quote_header(draw, quote, max_w, max_lines=5)
        q_line_h = max(32, round(q_size * 1.3))
        space_w = draw.textlength(" ", font=q_font)
        for line_i, row_words in enumerate(wrapped_rows):
            lw = sum(draw.textlength(w, font=q_font) for w in row_words) + space_w * max(0, len(row_words) - 1)
            x = max(70.0, (CANVAS_W - lw) / 2.0)
            y = 118 + line_i * q_line_h
            for w_idx, word in enumerate(row_words):
                is_hl = bool(highlight and word.strip(",.!?;:\"'…").lower() == highlight.lower())
                fill = (255, 214, 0, 255) if is_hl else (255, 255, 255, 255)
                draw.text((x, y), word, font=q_font, fill=fill)
                x += draw.textlength(word, font=q_font)
                if w_idx + 1 < len(row_words):
                    x += space_w

    if not page:
        return img

    palette = STYLE_PALETTES.get(style_name, STYLE_PALETTES["pop"])
    center_y = int(CANVAS_H * (0.50 if framing_mode == "split_screen" else (0.78 if framing_mode == "quote_card" else 0.68)))
    display_words = [w.text.upper() if style_name != "sweep" else w.text for w in page]

    font_main, font_pop, line_h, lines = _layout_caption_lines(draw, display_words, active_idx, style_name, max_w)
    start_y = center_y - (len(lines) * line_h) // 2

    for row_i, row in enumerate(lines):
        row_w = 0.0
        for pos, (idx, txt) in enumerate(row):
            font = font_pop if idx == active_idx else font_main
            if pos > 0:
                row_w += draw.textlength(" ", font=font_main)
            row_w += draw.textlength(txt, font=font)

        x = max(70.0, (CANVAS_W - row_w) / 2.0)
        y = start_y + row_i * line_h
        for pos, (idx, txt) in enumerate(row):
            is_active = idx == active_idx
            was_spoken = idx <= active_idx
            font = font_pop if is_active else font_main
            draw_y = y - (4 if is_active and style_name == "pop" else 0)

            if is_active and palette["pill"] is not None:
                pad_x, pad_y = 16, 10
                bbox = draw.textbbox((x, draw_y), txt, font=font)
                draw.rounded_rectangle(
                    [bbox[0] - pad_x, bbox[1] - pad_y, bbox[2] + pad_x, bbox[3] + pad_y],
                    radius=18,
                    fill=palette["pill"],
                )

            if style_name == "sweep":
                fill = palette["accent"] if was_spoken else palette["base"]
            else:
                fill = palette["accent"] if is_active else palette["base"]

            draw.text(
                (x, draw_y),
                txt,
                font=font,
                fill=fill,
                stroke_width=8 if palette["pill"] is None else 3,
                stroke_fill=(0, 0, 0, 240),
            )
            x += draw.textlength(txt, font=font)
            if pos + 1 < len(row):
                x += draw.textlength(" ", font=font_main)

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

    events: list[tuple[int, int, Path]] = []
    cursor = 0
    blank_png = save_state(f"blank:{framing_mode}:{quote_header}", None, -1)

    for p_idx, page in enumerate(pages):
        if not page or cursor >= duration_ms:
            break
        p_start = min(duration_ms, max(cursor, page[0].start_ms))
        if p_start > cursor:
            events.append((cursor, p_start, blank_png))
            cursor = p_start
        for w_idx, word in enumerate(page):
            if cursor >= duration_ms or word.start_ms >= duration_ms:
                break
            w_start = max(p_start if w_idx == 0 else cursor, word.start_ms)
            if w_start >= duration_ms:
                break
            next_start = page[w_idx + 1].start_ms if w_idx + 1 < len(page) else word.end_ms
            target_end = next_start if next_start > w_start else word.end_ms
            w_end = min(duration_ms, max(w_start + 1, target_end))
            if w_start > cursor:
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
    last_png = blank_png
    for s_ms, e_ms, png in events:
        if e_ms <= s_ms:
            continue
        dur_s = max(0.001, (e_ms - s_ms) / 1000.0)
        concat_lines.append(f"file '{png.name}'")
        concat_lines.append(f"duration {dur_s:.4f}")
        last_png = png
    concat_lines.append(f"file '{last_png.name}'")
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
    srt_content = build_srt(pages)
    vtt_content = build_vtt(pages)

    dur_s = duration_ms / 1000.0
    if not framing.has_video or src_width <= 0 or src_height <= 0:
        filter_complex = (
            f"[0:a]asplit=2[a_vis][a_main];"
            f"color=c=0x101420:s={CANVAS_W}x{CANVAS_H}:r=30:d={dur_s:.3f}[bg];"
            f"[a_vis]aformat=channel_layouts=mono,showwaves=s=920x260:mode=cline:rate=30:colors=0x38bdf8[waves];"
            f"[bg][waves]overlay=(W-w)/2:760:shortest=1[vbase];"
            f"[1:v]format=rgba[cap];"
            f"[vbase][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[vout];"
            f"[a_main]aresample=44100,loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )
    else:
        if framing.mode == "split_screen":
            half_h = CANVAS_H // 2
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

    uid = uuid.uuid4().hex[:8]
    tmp_mp4 = out_mp4.with_name(f".{out_mp4.stem}.partial.{uid}.mp4")
    tmp_srt = srt_path.with_name(f".{srt_path.name}.partial.{uid}")
    tmp_vtt = vtt_path.with_name(f".{vtt_path.name}.partial.{uid}")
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
    try:
        tmp_srt.write_text(srt_content, encoding="utf-8")
        tmp_vtt.write_text(vtt_content, encoding="utf-8")
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg clip render failed: {sanitize_error_message(proc.stderr[-600:], max_len=360)}")
        tmp_mp4.replace(out_mp4)
        tmp_srt.replace(srt_path)
        tmp_vtt.replace(vtt_path)
    finally:
        tmp_mp4.unlink(missing_ok=True)
        tmp_srt.unlink(missing_ok=True)
        tmp_vtt.unlink(missing_ok=True)
    return out_mp4, srt_path, vtt_path
