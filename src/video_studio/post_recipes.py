"""Saved post-production recipes and output inspection (G82).

Idiomatic Video Studio implementation of Aividio's ``PowerToolRecipes`` using bounded FFmpeg,
Pillow, and deterministic NumPy synthesis (no shell strings, no ImageMagick or SoX requirement,
and no hardcoded screen values — dimensions are derived from probed project media or explicit args).
"""

from __future__ import annotations

import hashlib
import math
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from video_studio import film_sfx
from video_studio.brand_kit import LowerThirdStyleSpec, render_lower_third_canvas
from video_studio.proc import run_bounded
from video_studio.render import FONT_PATH, RenderError, _ffmpeg, _threads, probe
from video_studio.render_filters import ClipFilterSpec, build_single_filter_expr

GradePreset = Literal["cinematic", "vintage", "dark_moody"]
TransitionKind = Literal["glitch", "zoom", "whip_pan"]
SplitStyle = Literal["vertical", "horizontal"]
TitleCardStyle = Literal["cinematic", "modern", "minimal"]
LowerThirdRecipeStyle = Literal["modern", "classic"]
SoundscapeMood = Literal["ambient", "dark", "upbeat"]

GRADE_PRESETS: tuple[GradePreset, ...] = ("cinematic", "vintage", "dark_moody")
TITLE_CARD_STYLES: tuple[TitleCardStyle, ...] = ("cinematic", "modern", "minimal")
LOWER_THIRD_RECIPE_STYLES: tuple[LowerThirdRecipeStyle, ...] = ("modern", "classic")
MIN_CARD_DURATION_S: float = 0.6
TRANSITION_XFADE_MAP: dict[TransitionKind, str] = {
    "glitch": "pixelize",
    "zoom": "zoomin",
    "whip_pan": "smoothleft",
}


@dataclass(frozen=True)
class VideoQualityReport:
    """Structured quality & stream inspection report for a rendered video."""

    file: str
    duration_s: float
    size_bytes: int
    bitrate: int
    format_name: str
    sha256: str
    video: dict[str, Any] = field(default_factory=dict)
    audio: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class KeyframeEntry:
    index: int
    timestamp_s: float
    path: str
    width: int
    height: int
    sha256: str


@dataclass(frozen=True)
class KeyframeReport:
    source: str
    duration_s: float
    frames: tuple[KeyframeEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "duration_s": self.duration_s,
            "count": len(self.frames),
            "frames": [asdict(f) for f in self.frames],
        }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_ffmpeg(args: list[str], *, timeout_s: int, label: str) -> None:
    cmd = [_ffmpeg(), "-hide_banner", "-y", *args]
    res = run_bounded(cmd, timeout=timeout_s)
    if res.returncode != 0:
        raise RenderError(f"{label} failed: {res.stderr.decode(errors='replace')[-400:]}")


def _probe_dims_dur(video: Path) -> tuple[int, int, float, bool]:
    info = probe(video)
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        raise RenderError(f"no video stream in {video}")
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = info.get("format") or {}
    dur = float(fmt.get("duration") or v.get("duration") or 0.0)
    return int(v["width"]), int(v["height"]), max(0.1, dur), a is not None


def parse_letterbox_ratio(ratio: str | float) -> float:
    """Parse and range-check a letterbox aspect ratio (e.g. ``'2.35:1'``, ``'16:9'``, or ``2.35``)."""
    if isinstance(ratio, bool):
        raise ValueError(f"invalid aspect ratio {ratio!r}")
    if isinstance(ratio, int | float):
        val = float(ratio)
    else:
        raw = str(ratio).strip()
        if not raw:
            raise ValueError(f"invalid aspect ratio {ratio!r}")
        if ":" in raw:
            parts = raw.split(":")
            if len(parts) != 2:
                raise ValueError(f"invalid aspect ratio {ratio!r}")
            try:
                num = float(parts[0].strip())
                den = float(parts[1].strip())
            except ValueError as exc:
                raise ValueError(f"invalid aspect ratio {ratio!r}") from exc
            if not math.isfinite(num) or not math.isfinite(den) or num <= 0.0 or den <= 0.0:
                raise ValueError(f"invalid aspect ratio {ratio!r}: numerator and denominator must be positive")
            val = num / den
        else:
            try:
                val = float(raw)
            except ValueError as exc:
                raise ValueError(f"invalid aspect ratio {ratio!r}") from exc
    if not math.isfinite(val) or val <= 0.2 or val > 10.0:
        raise ValueError(f"invalid aspect ratio {ratio!r}: must be between 0.2 and 10.0")
    return val


_parse_ratio = parse_letterbox_ratio


# ---------------------------------------------------------------------------
# Visual grade, grain, letterbox & vignette recipes
# ---------------------------------------------------------------------------


def apply_grade_recipe(
    video_path: Path | str,
    output_path: Path | str,
    *,
    preset: GradePreset = "cinematic",
    strength: float = 1.0,
    timeout_s: int = 300,
) -> Path:
    """Apply a saved color grade preset (``cinematic``, ``vintage``, ``dark_moody``) to a video."""
    src, dst = Path(video_path), Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video not found: {src}")
    if preset not in GRADE_PRESETS:
        raise ValueError(f"unknown grade preset {preset!r}; choose one of {', '.join(GRADE_PRESETS)}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    vf = build_single_filter_expr(ClipFilterSpec(name=preset, strength=strength))
    _run_ffmpeg(
        [
            "-i",
            str(src),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            *_threads(),
            "-movflags",
            "+faststart",
            str(dst),
        ],
        timeout_s=timeout_s,
        label=f"grade recipe ({preset})",
    )
    return dst


def add_film_grain(
    video_path: Path | str,
    output_path: Path | str,
    *,
    intensity: float = 0.3,
    timeout_s: int = 300,
) -> Path:
    """Add temporal+uniform film grain to a video (``intensity`` in ``[0.05, 1.0]``)."""
    src, dst = Path(video_path), Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video not found: {src}")
    strength = max(0.05, min(1.0, float(intensity)))
    dst.parent.mkdir(parents=True, exist_ok=True)
    vf = build_single_filter_expr(ClipFilterSpec(name="film_grain", strength=strength))
    _run_ffmpeg(
        [
            "-i",
            str(src),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            *_threads(),
            "-movflags",
            "+faststart",
            str(dst),
        ],
        timeout_s=timeout_s,
        label="film grain recipe",
    )
    return dst


def add_letterbox(
    video_path: Path | str,
    output_path: Path | str,
    *,
    ratio: str | float = "2.35:1",
    timeout_s: int = 300,
) -> Path:
    """Add black cinema letterbox bars computed from the input video's actual resolution."""
    src, dst = Path(video_path), Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video not found: {src}")
    target_ratio = _parse_ratio(ratio)
    width, height, _, _ = _probe_dims_dur(src)
    bar_h = max(0, math.floor((height - width / target_ratio) / 2.0))
    dst.parent.mkdir(parents=True, exist_ok=True)
    if bar_h < 1:
        shutil.copy2(src, dst)
        return dst
    from video_studio.render_filters import letterbox_filter_expr

    vf = letterbox_filter_expr(target_ratio)
    _run_ffmpeg(
        [
            "-i",
            str(src),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            *_threads(),
            "-movflags",
            "+faststart",
            str(dst),
        ],
        timeout_s=timeout_s,
        label=f"letterbox recipe ({ratio})",
    )
    return dst


def add_vignette(
    video_path: Path | str,
    output_path: Path | str,
    *,
    strength: float = 0.5,
    timeout_s: int = 300,
) -> Path:
    """Apply edge-darkening vignette (``strength`` in ``[0.0, 1.0]``)."""
    src, dst = Path(video_path), Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video not found: {src}")
    clamped = max(0.0, min(1.0, float(strength)))
    angle = math.pi / 6.0 + clamped * (math.pi / 3.0 - math.pi / 6.0)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            "-i",
            str(src),
            "-vf",
            f"vignette=angle={angle:.5f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            *_threads(),
            "-movflags",
            "+faststart",
            str(dst),
        ],
        timeout_s=timeout_s,
        label="vignette recipe",
    )
    return dst


# ---------------------------------------------------------------------------
# Transitions & split-screen recipes
# ---------------------------------------------------------------------------


def create_transition_recipe(
    clip_a: Path | str,
    clip_b: Path | str,
    output_path: Path | str,
    *,
    kind: TransitionKind = "glitch",
    duration_s: float = 0.5,
    timeout_s: int = 300,
) -> Path:
    """Join two clips with a saved ``glitch`` (pixelize), ``zoom`` (zoomin), or ``whip_pan`` (smoothleft) xfade."""
    src_a, src_b, dst = Path(clip_a), Path(clip_b), Path(output_path)
    if not src_a.is_file():
        raise FileNotFoundError(f"Clip A not found: {src_a}")
    if not src_b.is_file():
        raise FileNotFoundError(f"Clip B not found: {src_b}")
    if kind not in TRANSITION_XFADE_MAP:
        raise ValueError(f"unknown transition kind {kind!r}; choose one of {', '.join(TRANSITION_XFADE_MAP)}")

    w_a, h_a, dur_a, has_aud_a = _probe_dims_dur(src_a)
    _, _, dur_b, has_aud_b = _probe_dims_dur(src_b)
    trans_dur = max(0.1, min(float(duration_s), dur_a * 0.45, dur_b * 0.45))
    offset = max(0.0, dur_a - trans_dur)
    xfade_name = TRANSITION_XFADE_MAP[kind]

    dst.parent.mkdir(parents=True, exist_ok=True)
    v_filter = (
        f"[0:v]fps=30,scale={w_a}:{h_a}:force_original_aspect_ratio=decrease,"
        f"pad={w_a}:{h_a}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[va];"
        f"[1:v]fps=30,scale={w_a}:{h_a}:force_original_aspect_ratio=decrease,"
        f"pad={w_a}:{h_a}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[vb];"
        f"[va][vb]xfade=transition={xfade_name}:duration={trans_dur:.3f}:offset={offset:.3f}[v]"
    )

    args = ["-i", str(src_a), "-i", str(src_b)]
    if has_aud_a or has_aud_b:
        a_chain = (
            "[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[aa]"
            if has_aud_a
            else f"anullsrc=r=44100:cl=stereo,atrim=duration={dur_a:.3f},asetpts=PTS-STARTPTS[aa]"
        )
        b_chain = (
            "[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[ab]"
            if has_aud_b
            else f"anullsrc=r=44100:cl=stereo,atrim=duration={dur_b:.3f},asetpts=PTS-STARTPTS[ab]"
        )
        fc = f"{v_filter};{a_chain};{b_chain};[aa][ab]acrossfade=d={trans_dur:.3f}[a]"
        args += [
            "-filter_complex",
            fc,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
        ]
    else:
        args += [
            "-filter_complex",
            v_filter,
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-an",
        ]
    args += [*_threads(), "-movflags", "+faststart", str(dst)]
    _run_ffmpeg(args, timeout_s=timeout_s, label=f"transition recipe ({kind})")
    return dst


def create_split_screen(
    left_path: Path | str,
    right_path: Path | str,
    output_path: Path | str,
    *,
    style: SplitStyle = "vertical",
    width: int | None = None,
    height: int | None = None,
    timeout_s: int = 300,
) -> Path:
    """Compose two clips side-by-side (``vertical``) or top-bottom (``horizontal``)."""
    src_l, src_r, dst = Path(left_path), Path(right_path), Path(output_path)
    if not src_l.is_file():
        raise FileNotFoundError(f"Left clip not found: {src_l}")
    if not src_r.is_file():
        raise FileNotFoundError(f"Right clip not found: {src_r}")
    if style not in ("vertical", "horizontal"):
        raise ValueError("style must be 'vertical' or 'horizontal'")

    w_in, h_in, _, has_aud_l = _probe_dims_dur(src_l)
    out_w = (int(width) if width is not None else w_in) & ~1
    out_h = (int(height) if height is not None else h_in) & ~1
    half_w = (out_w // 2) & ~1
    half_h = (out_h // 2) & ~1

    if style == "vertical":
        fc = (
            f"[0:v]scale={half_w}:{out_h}:force_original_aspect_ratio=decrease,"
            f"pad={half_w}:{out_h}:(ow-iw)/2:(oh-ih)/2,setsar=1[l];"
            f"[1:v]scale={half_w}:{out_h}:force_original_aspect_ratio=decrease,"
            f"pad={half_w}:{out_h}:(ow-iw)/2:(oh-ih)/2,setsar=1[r];"
            "[l][r]hstack=inputs=2[v]"
        )
    else:
        fc = (
            f"[0:v]scale={out_w}:{half_h}:force_original_aspect_ratio=decrease,"
            f"pad={out_w}:{half_h}:(ow-iw)/2:(oh-ih)/2,setsar=1[t];"
            f"[1:v]scale={out_w}:{half_h}:force_original_aspect_ratio=decrease,"
            f"pad={out_w}:{half_h}:(ow-iw)/2:(oh-ih)/2,setsar=1[b];"
            "[t][b]vstack=inputs=2[v]"
        )

    dst.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-i",
        str(src_l),
        "-i",
        str(src_r),
        "-filter_complex",
        fc,
        "-map",
        "[v]",
    ]
    if has_aud_l:
        args += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "192k"]
    else:
        args += ["-an"]
    args += [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        *_threads(),
        "-shortest",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    _run_ffmpeg(args, timeout_s=timeout_s, label=f"split screen ({style})")
    return dst


# ---------------------------------------------------------------------------
# Title cards & lower-third recipes (pure Pillow + FFmpeg)
# ---------------------------------------------------------------------------


def _draw_vertical_gradient(
    width: int, height: int, top_rgb: tuple[int, int, int], bot_rgb: tuple[int, int, int]
) -> Image.Image:
    y = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None, None]
    top = np.array(top_rgb, dtype=np.float32)[None, None, :]
    bot = np.array(bot_rgb, dtype=np.float32)[None, None, :]
    arr = np.round(top * (1.0 - y) + bot * y).astype(np.uint8)
    arr = np.broadcast_to(arr, (height, width, 3)).copy()
    return Image.fromarray(arr, mode="RGB")


@dataclass(frozen=True)
class TitleCardLayout:
    title_lines: tuple[str, ...]
    subtitle_lines: tuple[str, ...]
    title_size: int
    sub_size: int
    title_line_height: int
    sub_line_height: int
    block_gap: int
    total_height: int


def _wrap_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
) -> list[str]:
    """Wrap *text* to fit within *max_width* pixels, splitting overlong tokens by character."""

    def _measure_w(s: str) -> int:
        if not s:
            return 0
        x0, _y0, x1, _y1 = draw.textbbox((0, 0), s, font=font)
        return int(x1 - x0)

    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        words = paragraph.split()
        if not words:
            continue
        cur = ""
        for word in words:
            candidate = f"{cur} {word}" if cur else word
            if _measure_w(candidate) <= max_width:
                cur = candidate
                continue
            if cur:
                lines.append(cur)
                cur = ""
            if _measure_w(word) <= max_width:
                cur = word
                continue
            # Single token wider than max_width: split by character so nothing clips off-canvas
            chunk = ""
            for ch in word:
                nxt = chunk + ch
                if chunk and _measure_w(nxt) > max_width:
                    lines.append(chunk)
                    chunk = ch
                else:
                    chunk = nxt
            if chunk:
                cur = chunk
        if cur:
            lines.append(cur)
    return lines


def layout_title_card_text(
    title: str,
    subtitle: str = "",
    *,
    width: int = 1080,
    height: int = 1920,
    style: TitleCardStyle = "cinematic",
) -> TitleCardLayout:
    """Measure, wrap, and auto-fit title and subtitle text to the canvas, or raise ValueError if it cannot fit."""
    title_clean = title.strip()
    if not title_clean:
        raise ValueError("title must be non-empty")
    sub_clean = subtitle.strip()
    w, h = int(width) & ~1, int(height) & ~1
    pad_x = max(12, int(round(w * 0.08)))
    pad_y = max(12, int(round(h * 0.08)))
    max_w = max(40, w - 2 * pad_x)
    max_h = max(40, h - 2 * pad_y)

    base_title = max(16, int(round(min(w, h) * (0.072 if style == "cinematic" else 0.085))))
    min_title = 12
    min_sub = 10
    probe_img = Image.new("RGB", (max(2, w), max(2, h)), (0, 0, 0))
    draw = ImageDraw.Draw(probe_img)

    sizes: list[int] = []
    sz = base_title
    while sz > min_title:
        sizes.append(sz)
        sz = max(min_title, min(sz - 2, int(round(sz * 0.9))))
    sizes.append(min_title)

    for title_size in sizes:
        sub_size = max(min_sub, int(round(title_size * 0.45)))
        title_font = ImageFont.truetype(str(FONT_PATH), title_size)
        sub_font = ImageFont.truetype(str(FONT_PATH), sub_size)
        title_lines = _wrap_text_lines(draw, title_clean, title_font, max_w)
        sub_lines = _wrap_text_lines(draw, sub_clean, sub_font, max_w) if sub_clean else []
        if not title_lines:
            continue

        title_widths = [
            int(draw.textbbox((0, 0), ln, font=title_font)[2] - draw.textbbox((0, 0), ln, font=title_font)[0])
            for ln in title_lines
        ]
        sub_widths = [
            int(draw.textbbox((0, 0), ln, font=sub_font)[2] - draw.textbbox((0, 0), ln, font=sub_font)[0])
            for ln in sub_lines
        ]
        if max(title_widths, default=0) > max_w or max(sub_widths, default=0) > max_w:
            continue

        t_ascent, t_descent = title_font.getmetrics()
        s_ascent, s_descent = sub_font.getmetrics()
        title_lh = max(title_size + 4, int(round((t_ascent + t_descent) * 1.18)))
        sub_lh = max(sub_size + 3, int(round((s_ascent + s_descent) * 1.18)))
        block_gap = max(8, int(round(title_size * 0.45))) if sub_lines else 0
        total_h = len(title_lines) * title_lh + block_gap + len(sub_lines) * sub_lh
        if total_h <= max_h:
            return TitleCardLayout(
                title_lines=tuple(title_lines),
                subtitle_lines=tuple(sub_lines),
                title_size=title_size,
                sub_size=sub_size,
                title_line_height=title_lh,
                sub_line_height=sub_lh,
                block_gap=block_gap,
                total_height=total_h,
            )

    raise ValueError(f"title/subtitle text does not fit within {w}x{h} title card canvas without clipping")


def create_title_card_recipe(
    title: str,
    output_path: Path | str,
    *,
    subtitle: str = "",
    duration_s: float = 3.0,
    style: TitleCardStyle = "cinematic",
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    timeout_s: int = 180,
) -> Path:
    """Render an animated fade-in/fade-out title card MP4 using Pillow + FFmpeg."""
    if not title.strip():
        raise ValueError("title must be non-empty")
    if style not in TITLE_CARD_STYLES:
        raise ValueError(f"style must be one of {', '.join(TITLE_CARD_STYLES)}")
    dur = float(duration_s)
    if dur < MIN_CARD_DURATION_S:
        raise ValueError(f"duration_s must be at least {MIN_CARD_DURATION_S}")
    w, h = int(width) & ~1, int(height) & ~1
    layout = layout_title_card_text(title, subtitle, width=w, height=h, style=style)
    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    if style == "cinematic":
        bg = _draw_vertical_gradient(w, h, (10, 10, 26), (26, 10, 46))
    elif style == "modern":
        bg = _draw_vertical_gradient(w, h, (102, 126, 234), (118, 75, 162))
    else:
        bg = Image.new("RGB", (w, h), (0, 0, 0))

    draw = ImageDraw.Draw(bg)
    title_font = ImageFont.truetype(str(FONT_PATH), layout.title_size)
    sub_font = ImageFont.truetype(str(FONT_PATH), layout.sub_size)

    y_cur = (h - layout.total_height) // 2
    for line in layout.title_lines:
        draw.text(
            (w // 2, y_cur + layout.title_line_height // 2), line, font=title_font, fill=(255, 255, 255), anchor="mm"
        )
        y_cur += layout.title_line_height
    if layout.subtitle_lines:
        y_cur += layout.block_gap
        for line in layout.subtitle_lines:
            draw.text(
                (w // 2, y_cur + layout.sub_line_height // 2), line, font=sub_font, fill=(220, 224, 235), anchor="mm"
            )
            y_cur += layout.sub_line_height

    fade_d = min(0.5, dur / 3.0)
    with tempfile.TemporaryDirectory(prefix="vs_title_card_") as tmp:
        card_png = Path(tmp) / "card.png"
        bg.save(card_png, format="PNG")
        _run_ffmpeg(
            [
                "-loop",
                "1",
                "-i",
                str(card_png),
                "-t",
                f"{dur:.3f}",
                "-r",
                str(int(fps)),
                "-vf",
                f"fade=t=in:st=0:d={fade_d:.3f},fade=t=out:st={max(0.0, dur - fade_d):.3f}:d={fade_d:.3f}",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                *_threads(),
                "-movflags",
                "+faststart",
                str(dst),
            ],
            timeout_s=timeout_s,
            label=f"title card ({style})",
        )
    return dst


def create_lower_third_recipe(
    title: str,
    output_path: Path | str,
    *,
    subtitle: str = "",
    duration_s: float = 4.0,
    style: LowerThirdRecipeStyle = "modern",
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    timeout_s: int = 180,
) -> Path:
    """Render a lower-third clip (ProRes 4444 with alpha for ``.mov``, or H.264 for ``.mp4``)."""
    if not title.strip():
        raise ValueError("title must be non-empty")
    if style not in LOWER_THIRD_RECIPE_STYLES:
        raise ValueError(f"style must be one of {', '.join(LOWER_THIRD_RECIPE_STYLES)}")
    dur = float(duration_s)
    if dur < MIN_CARD_DURATION_S:
        raise ValueError(f"duration_s must be at least {MIN_CARD_DURATION_S}")
    w, h = int(width) & ~1, int(height) & ~1
    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    lt_spec = (
        LowerThirdStyleSpec(
            bg_color="#000000B4",
            text_color="#FFFFFF",
            font_size=42,
            position="bottom-left",
            padding=24,
            margin_bottom=80,
        )
        if style == "modern"
        else LowerThirdStyleSpec(
            bg_color="#FFFFFFCC",
            text_color="#1A1A2E",
            font_size=38,
            position="bottom-left",
            padding=20,
            margin_bottom=80,
        )
    )
    fade_d = min(0.3, dur / 3.0)
    with tempfile.TemporaryDirectory(prefix="vs_lower_third_") as tmp:
        lt_png = Path(tmp) / "lower_third.png"
        render_lower_third_canvas(
            title.strip(),
            subtitle=subtitle.strip(),
            style=lt_spec,
            canvas_width=w,
            canvas_height=h,
            out_png=lt_png,
        )
        if dst.suffix.lower() == ".mov":
            codec_args = ["-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuva444p10le"]
            fade_out_st = max(0.0, dur - fade_d)
            vf = f"fade=t=in:st=0:d={fade_d:.3f}:alpha=1,fade=t=out:st={fade_out_st:.3f}:d={fade_d:.3f}:alpha=1"
        else:
            codec_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]
            vf = f"fade=t=in:st=0:d={fade_d:.3f},fade=t=out:st={max(0.0, dur - fade_d):.3f}:d={fade_d:.3f}"
        _run_ffmpeg(
            [
                "-loop",
                "1",
                "-i",
                str(lt_png),
                "-t",
                f"{dur:.3f}",
                "-r",
                str(int(fps)),
                "-vf",
                vf,
                *codec_args,
                *_threads(),
                str(dst),
            ],
            timeout_s=timeout_s,
            label=f"lower third ({style})",
        )
    return dst


# ---------------------------------------------------------------------------
# Procedural soundscape recipe (deterministic NumPy WAV, zero SoX dependency)
# ---------------------------------------------------------------------------


def create_soundscape_recipe(
    output_path: Path | str,
    *,
    duration_s: float = 5.0,
    mood: SoundscapeMood = "ambient",
    sample_rate: int = film_sfx.SAMPLE_RATE,
) -> Path:
    """Synthesize a deterministic offline stereo WAV soundscape (``ambient``, ``dark``, ``upbeat``)."""
    if mood not in ("ambient", "dark", "upbeat"):
        raise ValueError("mood must be 'ambient', 'dark', or 'upbeat'")
    dur = max(0.5, float(duration_s))
    n = int(round(dur * sample_rate))
    t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float64)

    if mood == "dark":
        lfo = 0.72 + 0.28 * np.sin(2.0 * np.pi * 0.5 * t)
        left = (
            0.50 * np.sin(2.0 * np.pi * 55.0 * t)
            + 0.30 * np.sin(2.0 * np.pi * 82.5 * t)
            + 0.18 * np.sin(2.0 * np.pi * 110.0 * t)
        ) * lfo
        right = (
            0.48 * np.sin(2.0 * np.pi * 55.2 * t)
            + 0.30 * np.sin(2.0 * np.pi * 82.3 * t)
            + 0.20 * np.sin(2.0 * np.pi * 110.4 * t)
        ) * lfo
    elif mood == "upbeat":
        pulse = 0.65 + 0.35 * np.maximum(0.0, np.sin(2.0 * np.pi * 2.0 * t))
        left = (
            0.45 * np.sin(2.0 * np.pi * 220.0 * t)
            + 0.32 * np.sin(2.0 * np.pi * 329.63 * t)
            + 0.22 * np.sin(2.0 * np.pi * 440.0 * t)
        ) * pulse
        right = (
            0.44 * np.sin(2.0 * np.pi * 220.5 * t)
            + 0.33 * np.sin(2.0 * np.pi * 330.1 * t)
            + 0.22 * np.sin(2.0 * np.pi * 440.8 * t)
        ) * pulse
    else:  # ambient
        shimmer = 0.80 + 0.20 * np.sin(2.0 * np.pi * 0.25 * t)
        left = (
            0.45 * np.sin(2.0 * np.pi * 220.0 * t)
            + 0.32 * np.sin(2.0 * np.pi * 277.18 * t)
            + 0.24 * np.sin(2.0 * np.pi * 329.63 * t)
        ) * shimmer
        right = (
            0.45 * np.sin(2.0 * np.pi * 220.4 * t)
            + 0.32 * np.sin(2.0 * np.pi * 277.6 * t)
            + 0.24 * np.sin(2.0 * np.pi * 330.0 * t)
        ) * shimmer

    fade_s = min(1.5, dur * 0.25)
    fade_n = max(1, int(round(fade_s * sample_rate)))
    env = np.ones(n, dtype=np.float64)
    ramp = np.linspace(0.0, 1.0, fade_n)
    env[:fade_n] *= ramp
    env[-fade_n:] *= ramp[::-1]

    stereo = np.stack([left * env, right * env], axis=1)
    peak = float(np.max(np.abs(stereo))) if stereo.size else 1.0
    if peak > 1e-9:
        stereo = stereo / peak * 0.45
    return film_sfx.write_wav(stereo, Path(output_path), sample_rate=sample_rate)


# ---------------------------------------------------------------------------
# Quality inspection & keyframe report recipes
# ---------------------------------------------------------------------------


def inspect_video_quality(video_path: Path | str, *, timeout_s: int = 60) -> VideoQualityReport:
    """Inspect a video file's format, codecs, dimensions, bitrate, audio streams, and SHA-256."""
    src = Path(video_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video not found: {src}")
    _ = timeout_s
    info = probe(src)
    fmt = info.get("format") or {}
    video_info: dict[str, Any] = {}
    audio_info: dict[str, Any] | None = None
    for s in info.get("streams") or []:
        if s.get("codec_type") == "video" and not video_info:
            video_info = {
                "codec": s.get("codec_name", ""),
                "width": int(s.get("width", 0)),
                "height": int(s.get("height", 0)),
                "fps": s.get("r_frame_rate", ""),
                "pix_fmt": s.get("pix_fmt", ""),
            }
        elif s.get("codec_type") == "audio" and audio_info is None:
            audio_info = {
                "codec": s.get("codec_name", ""),
                "sample_rate": int(s.get("sample_rate") or 0),
                "channels": int(s.get("channels") or 0),
                "bitrate": int(s.get("bit_rate") or 0),
            }
    return VideoQualityReport(
        file=str(src),
        duration_s=round(float(fmt.get("duration") or 0.0), 3),
        size_bytes=int(fmt.get("size") or src.stat().st_size),
        bitrate=int(fmt.get("bit_rate") or 0),
        format_name=str(fmt.get("format_name") or ""),
        sha256=_sha256_file(src),
        video=video_info,
        audio=audio_info,
    )


def extract_keyframe_report(
    video_path: Path | str,
    out_dir: Path | str,
    *,
    count: int = 6,
    timeout_s: int = 120,
) -> KeyframeReport:
    """Extract ``count`` evenly spaced PNG keyframes and return timestamps, dimensions, and SHA-256s."""
    src = Path(video_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video not found: {src}")
    n_frames = max(1, min(60, int(count)))
    _, _, duration_s, _ = _probe_dims_dur(src)
    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    entries: list[KeyframeEntry] = []
    for idx in range(n_frames):
        frac = (idx + 0.5) / n_frames if n_frames > 1 else 0.0
        ts = min(max(0.0, duration_s * frac), max(0.0, duration_s - 0.05))
        out_png = dest_dir / f"keyframe_{idx + 1:03d}.png"
        _run_ffmpeg(
            ["-ss", f"{ts:.3f}", "-i", str(src), "-frames:v", "1", str(out_png)],
            timeout_s=timeout_s,
            label=f"extract keyframe {idx + 1}",
        )
        with Image.open(out_png) as img:
            fw, fh = img.size
        entries.append(
            KeyframeEntry(
                index=idx + 1,
                timestamp_s=round(ts, 3),
                path=str(out_png),
                width=fw,
                height=fh,
                sha256=_sha256_file(out_png),
            )
        )

    return KeyframeReport(source=str(src), duration_s=round(duration_s, 3), frames=tuple(entries))


__all__ = [
    "GRADE_PRESETS",
    "LOWER_THIRD_RECIPE_STYLES",
    "MIN_CARD_DURATION_S",
    "TITLE_CARD_STYLES",
    "TRANSITION_XFADE_MAP",
    "GradePreset",
    "KeyframeEntry",
    "KeyframeReport",
    "LowerThirdRecipeStyle",
    "SoundscapeMood",
    "SplitStyle",
    "TitleCardStyle",
    "TransitionKind",
    "VideoQualityReport",
    "add_film_grain",
    "add_letterbox",
    "add_vignette",
    "apply_grade_recipe",
    "create_lower_third_recipe",
    "create_soundscape_recipe",
    "create_split_screen",
    "create_title_card_recipe",
    "create_transition_recipe",
    "extract_keyframe_report",
    "inspect_video_quality",
]
