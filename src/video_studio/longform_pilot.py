"""Long-form chaptered landscape pilots (3-5 min, 16:9) and coherent 9:16 vertical Short derivatives."""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import wave
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.captions import Cue, cues_for_sentence, to_srt, to_vtt
from video_studio.channels import SLUG, ChannelConfig
from video_studio.db import ChannelProfile
from video_studio.metadata import hashtags_from, transcript_tags
from video_studio.pilot import (
    PACKAGE_VERSION,
    SHORTS_MAX_S,
    BriefSource,
    PilotError,
    script_text_spoken,
    verify_package,
)
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import BT709_OUT, FONT_PATH

if TYPE_CHECKING:
    from video_studio.quotas import Plan

AspectRatio = Literal["16:9", "9:16"]

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
}

YOUTUBE_MIN_CHAPTER_MS = 10_000
YOUTUBE_MIN_CHAPTERS = 3
SHORT_CLOSING_POINTER = "Full breakdown in the main episode."

_SAFE_ENV_KEYS = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_SAFE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_SLUG_RE = re.compile(SLUG)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_FFMPEG_THREADS = ("-threads", "2")
_SAMPLE_RATE = 48_000


class PilotNotFoundError(LookupError):
    """Raised with 404 semantics when a pilot channel slug or path violates tenant isolation."""


class LongformCancelledError(PilotError):
    """Raised when a long-form render is cancelled between chapters or before final assembly."""


class ChapterBrief(BaseModel):
    """One self-contained chapter in a long-form pilot episode."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    title: str = Field(min_length=1, max_length=80)
    script: str = Field(min_length=20, max_length=4000)
    visual_heading: str = Field(default="", max_length=80)
    accent_hex: str = Field(default="#38BDF8", pattern=r"^#[0-9A-Fa-f]{6}$")
    highlight_for_short: bool = False
    target_duration_s: float | None = Field(default=None, ge=10.0, le=300.0)


class LongformPilotBrief(BaseModel):
    """Multi-chapter brief supporting 3-5 min 16:9 landscape episodes and 9:16 portrait packages."""

    model_config = ConfigDict(extra="forbid")

    series: str
    title: str = Field(min_length=1, max_length=100)
    chapters: list[ChapterBrief] = Field(min_length=3, max_length=20)
    sources: list[BriefSource] = Field(default_factory=list, max_length=30)
    no_sources_reason: str = Field(default="", max_length=500)
    call_to_action: int | None = Field(default=0, ge=0)
    aspect_ratio: AspectRatio = "16:9"
    min_duration_s: int = Field(default=180, ge=30, le=600)
    max_duration_s: int = Field(default=300, ge=30, le=900)

    @model_validator(mode="after")
    def _validate_brief_invariants(self) -> LongformPilotBrief:
        keys = [ch.key for ch in self.chapters]
        if len(set(keys)) != len(keys):
            raise ValueError("chapter keys must be unique")
        if self.min_duration_s > self.max_duration_s:
            raise ValueError("min_duration_s must be <= max_duration_s")
        if self.aspect_ratio == "9:16" and self.max_duration_s > SHORTS_MAX_S:
            raise ValueError(f"9:16 aspect_ratio max_duration_s cannot exceed {SHORTS_MAX_S}s")
        if self.max_duration_s < len(self.chapters) * 10:
            raise ValueError("max_duration_s cannot fit all chapters at >= 10s per chapter")
        return self


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k in _SAFE_ENV_KEYS if (v := os.environ.get(k))}
    env.setdefault("PATH", _DEFAULT_SAFE_PATH)
    return env


def _binary(name: Literal["ffmpeg", "ffprobe"]) -> str:
    exe = shutil.which(name, path=_scrubbed_env().get("PATH"))
    if not exe:
        raise PilotError(f"{name} is not installed")
    return exe


def _run_media_cmd(cmd: list[str], *, timeout_s: int) -> subprocess.CompletedProcess[str]:
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    try:
        proc = run_bounded(
            cmd,
            timeout=timeout_s,
            env=_scrubbed_env(),
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise PilotError(f"{Path(cmd[0]).name} timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise PilotError(f"{Path(cmd[0]).name} {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc

    if proc.returncode != 0:
        tail = str(proc.stderr)[-1800:].strip()
        raise PilotError(f"{Path(cmd[0]).name} failed (exit {proc.returncode}): {tail}")
    return subprocess.CompletedProcess(cmd, proc.returncode, str(proc.stdout), str(proc.stderr))


@contextmanager
def _atomic_sibling_path(dst_path: Path) -> Iterator[Path]:
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst.suffix or ".tmp"
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.stem}.", suffix=suffix, dir=str(dst.parent))
    os.close(fd)
    tmp = Path(raw_tmp)
    try:
        yield tmp
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _write_json_atomic(dst_path: Path, payload: Any) -> None:
    with _atomic_sibling_path(dst_path) as tmp:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _write_text_atomic(dst_path: Path, text: str) -> None:
    with _atomic_sibling_path(dst_path) as tmp:
        tmp.write_text(text, encoding="utf-8")


def _ensure_validated_brief(brief: LongformPilotBrief) -> LongformPilotBrief:
    if any(not isinstance(ch, ChapterBrief) for ch in brief.chapters):
        return LongformPilotBrief.model_validate(brief.model_dump())
    return brief


def validate_longform_brief(channel: ChannelConfig, brief: LongformPilotBrief) -> tuple[int, int]:
    """Validate brief compatibility with ChannelConfig and return (width, height)."""
    brief = _ensure_validated_brief(brief)
    if brief.aspect_ratio not in ASPECT_DIMENSIONS:
        raise PilotError(f"unsupported aspect_ratio: {brief.aspect_ratio}")
    if brief.aspect_ratio == "16:9" and channel.format != "long":
        raise PilotError("16:9 longform pilot requires channel.format == 'long'")

    series_keys = {s.key for s in channel.series}
    if brief.series not in series_keys:
        raise PilotError(
            f"series {brief.series!r} is not one of the channel's series: {', '.join(sorted(series_keys))}"
        )
    if not brief.sources and not brief.no_sources_reason.strip():
        raise PilotError("the brief has no sources; list them, or say why none are needed in no_sources_reason")

    if brief.call_to_action is not None:
        if channel.calls_to_action and brief.call_to_action >= len(channel.calls_to_action):
            raise PilotError(f"call_to_action {brief.call_to_action} is out of range")
        if not channel.calls_to_action and brief.call_to_action > 0:
            raise PilotError(f"call_to_action {brief.call_to_action} is out of range")

    return ASPECT_DIMENSIONS[brief.aspect_ratio]


def _format_yt_timestamp(ms: int) -> str:
    total_s = ms // 1000
    hours, rem = divmod(total_s, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_youtube_chapters(
    chapters_with_offsets: Sequence[dict[str, Any]],
    *,
    total_duration_ms: int | None = None,
) -> str:
    """Format and validate YouTube description chapters (00:00 start, >= 3 chapters, >= 10s each)."""
    if len(chapters_with_offsets) < YOUTUBE_MIN_CHAPTERS:
        raise PilotError(f"YouTube chapters require at least {YOUTUBE_MIN_CHAPTERS} entries")

    parsed: list[tuple[int, int | None, str]] = []
    for idx, entry in enumerate(chapters_with_offsets):
        if not isinstance(entry, dict):
            raise PilotError(f"chapter {idx} must be a mapping")
        raw_start = entry.get("start_ms")
        raw_dur = entry.get("duration_ms")
        raw_title = entry.get("title")
        if type(raw_start) is not int or raw_start < 0:
            raise PilotError(f"chapter {idx} start_ms must be a non-negative int")
        if raw_dur is not None and (type(raw_dur) is not int or raw_dur < YOUTUBE_MIN_CHAPTER_MS):
            raise PilotError(f"chapter {idx} duration_ms must be >= {YOUTUBE_MIN_CHAPTER_MS}")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise PilotError(f"chapter {idx} title must be non-empty")
        clean_title = " ".join(raw_title.split())
        parsed.append((raw_start, raw_dur, clean_title))

    if parsed[0][0] != 0:
        raise PilotError("first YouTube chapter must start at 00:00 (start_ms == 0)")

    for i in range(len(parsed) - 1):
        cur_start, cur_dur, _ = parsed[i]
        nxt_start, _, _ = parsed[i + 1]
        if nxt_start <= cur_start:
            raise PilotError("YouTube chapter start_ms values must be strictly increasing")
        if nxt_start - cur_start < YOUTUBE_MIN_CHAPTER_MS:
            raise PilotError("every YouTube chapter must be at least 10 seconds long")
        if cur_dur is not None and cur_dur < YOUTUBE_MIN_CHAPTER_MS:
            raise PilotError("every YouTube chapter must be at least 10 seconds long")

    last_start, last_dur, _ = parsed[-1]
    if last_dur is not None and last_dur < YOUTUBE_MIN_CHAPTER_MS:
        raise PilotError("final YouTube chapter must be at least 10 seconds long")
    if total_duration_ms is not None and total_duration_ms - last_start < YOUTUBE_MIN_CHAPTER_MS:
        raise PilotError("final YouTube chapter must be at least 10 seconds long")

    return "\n".join(f"{_format_yt_timestamp(start_ms)} {title}" for start_ms, _, title in parsed)


def resolve_tenant_pilot_dir(
    storage_root: Path,
    tenant_id: uuid.UUID,
    slug: str,
    *,
    session: Session | None = None,
) -> Path:
    """Resolve a tenant's pilot workspace directory with strict 404 isolation and symlink checks."""
    if not isinstance(tenant_id, uuid.UUID):
        raise PilotNotFoundError("pilot channel not found")
    if not isinstance(slug, str) or "\x00" in slug or "/" in slug or "\\" in slug or ".." in slug:
        raise PilotNotFoundError("pilot channel not found")
    if not _SLUG_RE.fullmatch(slug):
        raise PilotNotFoundError("pilot channel not found")

    if session is not None:
        profile = session.execute(select(ChannelProfile).where(ChannelProfile.slug == slug)).scalar_one_or_none()
        if profile is None or profile.tenant_id != tenant_id:
            raise PilotNotFoundError("pilot channel not found")

    base_root = Path(storage_root).resolve()
    raw_tenant = base_root / str(tenant_id)
    if raw_tenant.is_symlink():
        raise PilotNotFoundError("pilot channel not found")
    tenant_root = raw_tenant.resolve()
    if tenant_root == base_root or not tenant_root.is_relative_to(base_root):
        raise PilotNotFoundError("pilot channel not found")

    pilots_dir = tenant_root / "pilots"
    if pilots_dir.is_symlink():
        raise PilotNotFoundError("pilot channel not found")
    raw_target = pilots_dir / slug
    if raw_target.is_symlink():
        raise PilotNotFoundError("pilot channel not found")

    try:
        resolved = raw_target.resolve()
    except OSError as exc:
        raise PilotNotFoundError("pilot channel not found") from exc

    if resolved == tenant_root or not resolved.is_relative_to(tenant_root):
        raise PilotNotFoundError("pilot channel not found")
    return resolved


@lru_cache(maxsize=8)
def _voiced_wavetable(f0_hz: int) -> array.array[int]:
    """One-second 48 kHz loopable harmonic wavetable with vowel-like formant weights."""
    harmonics = ((1, 1.00), (2, 0.72), (3, 0.50), (4, 0.34), (5, 0.22), (6, 0.14), (7, 0.08))
    norm = sum(weight for _, weight in harmonics)
    peak = 14_800.0
    two_pi_over_sr = 2.0 * math.pi / _SAMPLE_RATE
    samples = array.array("h", [0] * _SAMPLE_RATE)
    for idx in range(_SAMPLE_RATE):
        phase = two_pi_over_sr * idx * f0_hz
        val = sum(weight * math.sin(mult * phase) for mult, weight in harmonics) / norm
        samples[idx] = int(round(val * peak))
    return samples


@lru_cache(maxsize=1)
def _pause_wavetable() -> array.array[int]:
    """Low-level (-32 dBFS) room-tone table for natural inter-syllable cadence pauses."""
    two_pi_over_sr = 2.0 * math.pi / _SAMPLE_RATE
    samples = array.array("h", [0] * _SAMPLE_RATE)
    for idx in range(_SAMPLE_RATE):
        samples[idx] = int(round(750.0 * math.sin(two_pi_over_sr * idx * 120)))
    return samples


def _synthesize_speech_cadence_wav(spoken_script: str, duration_ms: int, out_wav: Path) -> None:
    """Synthesize deterministic voiced syllable-cadence 48 kHz mono PCM WAV offline."""
    total_samples = max(4800, round(duration_ms * _SAMPLE_RATE / 1000.0))
    pitches = (_voiced_wavetable(132), _voiced_wavetable(148), _voiced_wavetable(165))
    pause_tbl = _pause_wavetable()

    words = re.findall(r"[A-Za-z0-9']+", spoken_script) or ["narration"]
    pcm = array.array("h")
    word_idx = 0

    while len(pcm) < total_samples:
        word = words[word_idx % len(words)]
        digest = hashlib.blake2b(f"{word_idx}:{word}".encode(), digest_size=4).digest()
        pitch_tbl = pitches[digest[0] % len(pitches)]
        voiced_len = min(total_samples - len(pcm), 8_400 + (digest[1] % 5) * 1_200)
        start_pos = len(pcm) % _SAMPLE_RATE
        while voiced_len > 0:
            take = min(voiced_len, _SAMPLE_RATE - start_pos)
            pcm.extend(pitch_tbl[start_pos : start_pos + take])
            voiced_len -= take
            start_pos = (start_pos + take) % _SAMPLE_RATE

        rem = total_samples - len(pcm)
        if rem > 0:
            pause_len = min(rem, 1_920 + (digest[2] % 3) * 480)
            p_pos = len(pcm) % _SAMPLE_RATE
            while pause_len > 0:
                take = min(pause_len, _SAMPLE_RATE - p_pos)
                pcm.extend(pause_tbl[p_pos : p_pos + take])
                pause_len -= take
                p_pos = (p_pos + take) % _SAMPLE_RATE
        word_idx += 1

    with _atomic_sibling_path(out_wav) as tmp_wav, wave.open(str(tmp_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SAMPLE_RATE)
        wf.writeframes(pcm[:total_samples].tobytes())


def _hex_rgb(hex_color: str) -> tuple[int, int, int]:
    raw = hex_color.lstrip("#")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


@lru_cache(maxsize=16)
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(str(FONT_PATH), size=size)
    except OSError:
        return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = [words[0]]
    for word in words[1:]:
        trial = f"{lines[-1]} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            lines[-1] = trial
        else:
            lines.append(word)
    return lines


def _build_chapter_cues(spoken_script: str, duration_ms: int, *, landscape: bool) -> list[Cue]:
    clean = " ".join(spoken_script.split())
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()] or [clean]
    usable_ms = max(600, duration_ms - 120)
    weights = [max(1, len(re.sub(r"\W", "", s))) for s in sentences]
    total_w = sum(weights)
    max_words = 8 if landscape else 4

    cues: list[Cue] = []
    cursor = 0
    acc = 0
    for sentence, weight in zip(sentences, weights, strict=True):
        acc += weight
        end = round(usable_ms * acc / total_w)
        seg_dur = max(100, end - cursor)
        cues.extend(cues_for_sentence(sentence, cursor, seg_dur, max_words=max_words))
        cursor = max(cursor, cues[-1].start_ms + cues[-1].duration_ms if cues else end)
    return cues


def _render_chapter_base_canvas(
    *,
    width: int,
    height: int,
    chapter_index: int,
    total_chapters: int,
    episode_title: str,
    chapter_title: str,
    visual_heading: str,
    accent_hex: str,
    short_derivative: bool = False,
) -> Image.Image:
    accent = _hex_rgb(accent_hex)
    canvas = Image.new("RGB", (width, height), (15, 23, 42))
    draw = ImageDraw.Draw(canvas)

    # Subtle architectural grid for crisp luminance structure
    step = 96 if width >= height else 84
    for gx in range(0, width, step):
        draw.line([(gx, 0), (gx, height)], fill=(30, 41, 59), width=2)
    for gy in range(0, height, step):
        draw.line([(0, gy), (width, gy)], fill=(30, 41, 59), width=2)

    if width >= height:
        # 16:9 Landscape chapter layout (1920x1080)
        draw.rectangle([0, 0, width, 18], fill=accent)
        draw.rounded_rectangle([84, 72, 1180, 690], radius=28, fill=(24, 35, 58), outline=accent, width=4)
        draw.rounded_rectangle([1220, 72, width - 84, 690], radius=28, fill=(241, 245, 249))

        badge_font = _font(28)
        title_font = _font(56)
        sub_font = _font(34)
        ep_font = _font(24)

        badge_text = f"CHAPTER {chapter_index + 1:02d} / {total_chapters:02d}"
        draw.rounded_rectangle([124, 112, 430, 166], radius=12, fill=accent)
        draw.text((144, 123), badge_text, font=badge_font, fill=(10, 15, 28))

        draw.text((124, 194), episode_title[:64], font=ep_font, fill=(148, 163, 184))
        t_lines = _wrap_text(draw, chapter_title, title_font, 980)[:3]
        ty = 246
        for line in t_lines:
            draw.text((124, ty), line, font=title_font, fill=(248, 250, 252))
            ty += 70

        heading = visual_heading or chapter_title
        h_lines = _wrap_text(draw, heading, sub_font, 530)[:5]
        draw.rounded_rectangle([1256, 116, width - 120, 174], radius=10, fill=accent)
        draw.text((1278, 128), "KEY TAKEAWAY", font=badge_font, fill=(10, 15, 28))
        hy = 216
        for line in h_lines:
            draw.text((1260, hy), line, font=sub_font, fill=(15, 23, 42))
            hy += 50
        # High-contrast visual bars inside right card
        for bar_i, frac in enumerate((0.86, 0.64, 0.92, 0.52)):
            by = 480 + bar_i * 44
            bar_w = int(520 * frac)
            draw.rounded_rectangle([1260, by, 1260 + 520, by + 24], radius=8, fill=(203, 213, 225))
            draw.rounded_rectangle([1260, by, 1260 + bar_w, by + 24], radius=8, fill=accent)
    else:
        # 9:16 Portrait layout (1080x1920) — dedicated vertical layout inside Shorts safe zones
        draw.rectangle([0, 0, width, 20], fill=accent)
        draw.rounded_rectangle([96, 190, width - 96, 760], radius=30, fill=(24, 35, 58), outline=accent, width=4)
        draw.rounded_rectangle([96, 800, width - 96, 1180], radius=30, fill=(241, 245, 249))

        badge_font = _font(30)
        title_font = _font(54)
        sub_font = _font(36)
        footer_font = _font(28)

        badge_label = "SHORT HIGHLIGHT" if short_derivative else f"PART {chapter_index + 1:02d} / {total_chapters:02d}"
        draw.rounded_rectangle([136, 234, 520, 294], radius=14, fill=accent)
        draw.text((160, 247), badge_label, font=badge_font, fill=(10, 15, 28))

        t_lines = _wrap_text(draw, chapter_title, title_font, width - 272)[:4]
        ty = 334
        for line in t_lines:
            draw.text((136, ty), line, font=title_font, fill=(248, 250, 252))
            ty += 68

        heading = visual_heading or episode_title
        h_lines = _wrap_text(draw, heading, sub_font, width - 272)[:4]
        hy = 850
        for line in h_lines:
            draw.text((136, hy), line, font=sub_font, fill=(15, 23, 42))
            hy += 52
        for bar_i, frac in enumerate((0.88, 0.68, 0.94)):
            by = 1045 + bar_i * 36
            bar_w = int((width - 272) * frac)
            draw.rounded_rectangle([136, by, width - 136, by + 20], radius=8, fill=(203, 213, 225))
            draw.rounded_rectangle([136, by, 136 + bar_w, by + 20], radius=8, fill=accent)

        if short_derivative:
            draw.rounded_rectangle(
                [110, 1690, width - 110, 1766], radius=16, fill=(24, 35, 58), outline=accent, width=3
            )
            draw.text((156, 1712), "FULL BREAKDOWN IN MAIN EPISODE", font=footer_font, fill=(248, 250, 252))

    return canvas


def _draw_cue_card(
    base_canvas: Image.Image,
    cue_text: str,
    *,
    progress: float,
    accent_hex: str,
) -> Image.Image:
    frame = base_canvas.copy()
    draw = ImageDraw.Draw(frame)
    width, height = frame.size
    accent = _hex_rgb(accent_hex)

    if width >= height:
        cap_font = _font(44)
        max_w = width - 280
        lines = _wrap_text(draw, cue_text, cap_font, max_w)[:2]
        box_top = 760
        box_bot = 948
        draw.rounded_rectangle(
            [96, box_top, width - 96, box_bot], radius=24, fill=(9, 14, 26), outline=(71, 85, 105), width=2
        )
        cy = box_top + (box_bot - box_top - len(lines) * 56) // 2
        for line in lines:
            lw = draw.textlength(line, font=cap_font)
            draw.text(
                ((width - lw) / 2, cy),
                line,
                font=cap_font,
                fill=(255, 255, 255),
                stroke_width=3,
                stroke_fill=(0, 0, 0),
            )
            cy += 56
        # Bottom progress bar
        bar_left, bar_right, bar_y = 96, width - 96, 1004
        draw.rounded_rectangle([bar_left, bar_y, bar_right, bar_y + 16], radius=8, fill=(30, 41, 59))
        fill_w = max(18, round((bar_right - bar_left) * min(1.0, max(0.04, progress))))
        draw.rounded_rectangle([bar_left, bar_y, bar_left + fill_w, bar_y + 16], radius=8, fill=accent)
    else:
        cap_font = _font(46)
        max_w = width - 240
        lines = _wrap_text(draw, cue_text, cap_font, max_w)[:3]
        box_top = 1260
        box_bot = 1540
        draw.rounded_rectangle(
            [96, box_top, width - 96, box_bot], radius=26, fill=(9, 14, 26), outline=(71, 85, 105), width=2
        )
        cy = box_top + (box_bot - box_top - len(lines) * 60) // 2
        for line in lines:
            lw = draw.textlength(line, font=cap_font)
            draw.text(
                ((width - lw) / 2, cy),
                line,
                font=cap_font,
                fill=(255, 255, 255),
                stroke_width=3,
                stroke_fill=(0, 0, 0),
            )
            cy += 60
        bar_left, bar_right, bar_y = 96, width - 96, 1610
        draw.rounded_rectangle([bar_left, bar_y, bar_right, bar_y + 16], radius=8, fill=(30, 41, 59))
        fill_w = max(18, round((bar_right - bar_left) * min(1.0, max(0.04, progress))))
        draw.rounded_rectangle([bar_left, bar_y, bar_left + fill_w, bar_y + 16], radius=8, fill=accent)

    return frame


def _compute_chapter_duration_ms(
    ch: ChapterBrief,
    spoken_script: str,
    *,
    num_chapters: int,
    min_episode_s: int,
    max_episode_s: int,
    speed: float,
    fps: int,
) -> int:
    """Compute chapter duration independently of sibling chapters so edits stay chapter-local."""
    words = re.findall(r"[A-Za-z0-9']+", spoken_script)
    est_s = max(10.5, len(words) / (2.5 * max(0.7, speed)) + 1.5)
    if ch.target_duration_s is not None:
        est_s = ch.target_duration_s

    span_s = max_episode_s - min_episode_s
    if span_s >= num_chapters:
        floor_s = max(10.5, min_episode_s / num_chapters + 0.4)
        ceil_s = max(floor_s, max_episode_s / num_chapters - 0.4)
        clamped_s = min(ceil_s, max(floor_s, est_s))
    else:
        clamped_s = max(10.2, (min_episode_s + max_episode_s) / (2.0 * num_chapters))

    frames = max(int(math.ceil(10.2 * fps)), round(clamped_s * fps))
    return round(frames * 1000.0 / fps)


def _render_segment_mp4(
    *,
    base_canvas: Image.Image,
    cues: list[Cue],
    spoken_script: str,
    duration_ms: int,
    accent_hex: str,
    fps: int,
    out_mp4: Path,
    timeout_s: int = 240,
) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    duration_s = duration_ms / 1000.0

    with tempfile.TemporaryDirectory(prefix=".pilot_seg_", dir=str(out_mp4.parent)) as raw_tmp:
        tmp_dir = Path(raw_tmp)
        wav_path = tmp_dir / "narration.wav"
        _synthesize_speech_cadence_wav(spoken_script, duration_ms, wav_path)

        concat_lines: list[str] = []
        last_card_path: Path | None = None
        for idx, cue in enumerate(cues):
            start_ms = 0 if idx == 0 else cue.start_ms
            end_ms = duration_ms if idx == len(cues) - 1 else cues[idx + 1].start_ms
            seg_s = max(1.0 / fps, (end_ms - start_ms) / 1000.0)
            card_img = _draw_cue_card(
                base_canvas,
                cue.text,
                progress=(idx + 1) / max(1, len(cues)),
                accent_hex=accent_hex,
            )
            card_path = tmp_dir / f"card_{idx:03d}.png"
            card_img.save(card_path, format="PNG", compress_level=1)
            last_card_path = card_path
            escaped = str(card_path).replace("'", "'\\''")
            concat_lines.append(f"file '{escaped}'")
            concat_lines.append(f"duration {seg_s:.6f}")

        assert last_card_path is not None
        escaped_last = str(last_card_path).replace("'", "'\\''")
        concat_lines.append(f"file '{escaped_last}'")

        concat_file = tmp_dir / "cards_concat.txt"
        concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

        rendered_tmp = tmp_dir / "segment.mp4"
        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                "-protocol_whitelist",
                "file,concat,subfile",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-i",
                str(wav_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-t",
                f"{duration_s:.6f}",
                "-vf",
                f"fps={fps},format=yuv420p",
                *BT709_OUT,
                *_FFMPEG_THREADS,
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "21",
                "-profile:v",
                "high",
                "-level:v",
                "4.1",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-video_track_timescale",
                "90000",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(_SAMPLE_RATE),
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(rendered_tmp),
            ],
            timeout_s=timeout_s,
        )
        os.replace(rendered_tmp, out_mp4)


def _probe_duration_ms(mp4_path: Path, *, timeout_s: int = 60) -> int:
    proc = _run_media_cmd(
        [
            _binary("ffprobe"),
            "-hide_banner",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(mp4_path),
        ],
        timeout_s=timeout_s,
    )
    data = json.loads(proc.stdout)
    dur_s = float(data.get("format", {}).get("duration") or 0.0)
    if dur_s <= 0:
        raise PilotError(f"invalid duration probed from {mp4_path.name}")
    return round(dur_s * 1000.0)


def _chapter_spoken_script(
    channel: ChannelConfig,
    brief: LongformPilotBrief,
    chapter_index: int,
) -> str:
    ch = brief.chapters[chapter_index]
    spoken = script_text_spoken(ch.script).strip()
    is_final = chapter_index == len(brief.chapters) - 1
    if is_final and brief.call_to_action is not None and channel.calls_to_action:
        cta = channel.calls_to_action[brief.call_to_action].strip()
        if cta and cta not in spoken:
            spoken = f"{spoken} {cta}".strip()
    return spoken


def build_longform_package(
    channel: ChannelConfig,
    brief: LongformPilotBrief,
    episode_dir: Path,
    *,
    channel_slug: str = "longform-pilot",
    fps: int = 30,
    timeout_s: int = 300,
    plan: Plan | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[float, str], None] | None = None,
) -> dict[str, Any]:
    """Render or resume a multi-chapter long-form pilot package and verify all 8 checks."""
    if type(fps) is not int or fps not in (24, 25, 30, 60):
        raise ValueError("fps must be one of (24, 25, 30, 60)")

    brief = _ensure_validated_brief(brief)
    width, height = validate_longform_brief(channel, brief)
    if plan is not None and brief.max_duration_s > plan.max_video_seconds:
        raise PilotError(
            f"brief max_duration_s ({brief.max_duration_s}s) exceeds plan '{plan.name}' "
            f"limit of {plan.max_video_seconds}s"
        )
    episode_dir = Path(episode_dir)
    chapters_root = episode_dir / "chapters"
    chapters_root.mkdir(parents=True, exist_ok=True)

    started_at = datetime.now(UTC)
    speed = channel.speed or 1.0
    num_chapters = len(brief.chapters)
    landscape = width >= height

    chapter_records: list[dict[str, Any]] = []
    chapter_reuse: dict[str, bool] = {}
    all_cues: list[Cue] = []
    spoken_parts: list[str] = []
    chapter_mp4_paths: list[Path] = []
    offset_ms = 0

    for idx, ch in enumerate(brief.chapters):
        if is_cancelled is not None and is_cancelled():
            raise LongformCancelledError(f"cancelled before chapter {idx + 1}/{num_chapters} ({ch.key})")
        if on_progress is not None:
            on_progress(round(0.8 * idx / max(1, num_chapters), 4), f"chapter {idx + 1}/{num_chapters}: {ch.key}")
        ch_dir = chapters_root / f"{idx:02d}-{ch.key}"
        ch_dir.mkdir(parents=True, exist_ok=True)
        ch_mp4 = ch_dir / "chapter.mp4"
        ch_srt = ch_dir / "captions.srt"
        ch_manifest_path = ch_dir / "chapter_manifest.json"

        spoken = _chapter_spoken_script(channel, brief, idx)
        spoken_parts.append(spoken)
        planned_dur_ms = _compute_chapter_duration_ms(
            ch,
            spoken,
            num_chapters=num_chapters,
            min_episode_s=brief.min_duration_s,
            max_episode_s=brief.max_duration_s,
            speed=speed,
            fps=fps,
        )

        fp_payload = {
            "chapter": ch.model_dump(mode="json"),
            "chapter_index": idx,
            "num_chapters": num_chapters,
            "episode_title": brief.title,
            "spoken_script": spoken,
            "planned_duration_ms": planned_dur_ms,
            "dimensions": [width, height],
            "fps": fps,
            "voice": channel.voice,
            "speed": speed,
            "caption_style": channel.caption_style,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fp_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        reused = False
        actual_dur_ms = planned_dur_ms
        local_cues: list[Cue] = []

        if ch_manifest_path.is_file() and ch_mp4.is_file() and ch_srt.is_file():
            try:
                saved_ch = json.loads(ch_manifest_path.read_text(encoding="utf-8"))
                if saved_ch.get("input_fingerprint") == fingerprint and _sha256_path(ch_mp4) == saved_ch.get(
                    "mp4_sha256"
                ):
                    reused = True
                    actual_dur_ms = int(saved_ch["duration_ms"])
                    local_cues = [Cue(c["text"], int(c["start_ms"]), int(c["duration_ms"])) for c in saved_ch["cues"]]
            except (OSError, ValueError, KeyError, TypeError):
                reused = False

        if not reused:
            local_cues = _build_chapter_cues(spoken, planned_dur_ms, landscape=landscape)
            base_canvas = _render_chapter_base_canvas(
                width=width,
                height=height,
                chapter_index=idx,
                total_chapters=num_chapters,
                episode_title=brief.title,
                chapter_title=ch.title,
                visual_heading=ch.visual_heading,
                accent_hex=ch.accent_hex,
                short_derivative=False,
            )
            _render_segment_mp4(
                base_canvas=base_canvas,
                cues=local_cues,
                spoken_script=spoken,
                duration_ms=planned_dur_ms,
                accent_hex=ch.accent_hex,
                fps=fps,
                out_mp4=ch_mp4,
                timeout_s=timeout_s,
            )
            actual_dur_ms = _probe_duration_ms(ch_mp4)
            _write_text_atomic(ch_srt, to_srt(local_cues))
            mp4_sha = _sha256_path(ch_mp4)
            _write_json_atomic(
                ch_manifest_path,
                {
                    "index": idx,
                    "key": ch.key,
                    "title": ch.title,
                    "input_fingerprint": fingerprint,
                    "mp4_sha256": mp4_sha,
                    "duration_ms": actual_dur_ms,
                    "spoken_script": spoken,
                    "cues": [
                        {"text": c.text, "start_ms": c.start_ms, "duration_ms": c.duration_ms} for c in local_cues
                    ],
                },
            )
        else:
            mp4_sha = _sha256_path(ch_mp4)

        chapter_reuse[ch.key] = reused
        chapter_mp4_paths.append(ch_mp4)

        for c in local_cues:
            all_cues.append(Cue(c.text, offset_ms + c.start_ms, c.duration_ms))

        chapter_records.append(
            {
                "index": idx,
                "key": ch.key,
                "title": ch.title,
                "start_ms": offset_ms,
                "duration_ms": actual_dur_ms,
                "mp4_path": str(ch_mp4.relative_to(episode_dir)),
                "mp4_sha256": mp4_sha,
                "reused": reused,
            }
        )
        offset_ms += actual_dur_ms

    if is_cancelled is not None and is_cancelled():
        raise LongformCancelledError("cancelled before episode assembly")
    if on_progress is not None:
        on_progress(0.85, "assembling chapters")

    # Concatenate chapter MP4s via stream-copy video + seamless AAC audio into output.mp4
    out_mp4 = episode_dir / "output.mp4"
    with tempfile.TemporaryDirectory(prefix=".concat_ep_", dir=str(episode_dir)) as raw_concat_dir:
        concat_dir = Path(raw_concat_dir)
        concat_list = concat_dir / "chapters.txt"
        concat_list.write_text(
            "\n".join("file '" + str(p).replace("'", "'\\''") + "'" for p in chapter_mp4_paths) + "\n",
            encoding="utf-8",
        )
        assembled_tmp = concat_dir / "assembled.mp4"
        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                "-protocol_whitelist",
                "file,concat,subfile",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                *_FFMPEG_THREADS,
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(_SAMPLE_RATE),
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(assembled_tmp),
            ],
            timeout_s=timeout_s,
        )
        os.replace(assembled_tmp, out_mp4)

    total_duration_ms = _probe_duration_ms(out_mp4)
    # Clamp any trailing cue neatly inside probed total_duration_ms
    clamped_cues: list[Cue] = []
    max_end_ms = max(200, total_duration_ms - 40)
    for cue in all_cues:
        if cue.start_ms >= max_end_ms:
            break
        end_ms = min(max_end_ms, cue.start_ms + cue.duration_ms)
        clamped_cues.append(Cue(cue.text, cue.start_ms, max(1, end_ms - cue.start_ms)))

    _write_text_atomic(episode_dir / "captions.srt", to_srt(clamped_cues))
    _write_text_atomic(episode_dir / "captions.vtt", to_vtt(clamped_cues))

    yt_chapters_block = format_youtube_chapters(chapter_records, total_duration_ms=total_duration_ms)

    _write_json_atomic(
        episode_dir / "timeline.json",
        {
            "version": "1",
            "width": width,
            "height": height,
            "fps": fps,
            "duration_ms": total_duration_ms,
            "chapters": chapter_records,
        },
    )

    full_spoken_script = "\n\n".join(spoken_parts)
    desc_sections = [
        f"{brief.title} — {brief.chapters[0].title}.",
        f"Chapters:\n{yt_chapters_block}",
    ]
    if brief.sources:
        src_lines = [f"- {s.publisher}: {s.url}" for s in brief.sources[:8]]
        desc_sections.append("Sources:\n" + "\n".join(src_lines))
    notice = channel.disclosures.description_notice.strip()
    if notice:
        desc_sections.append(notice)

    tags = transcript_tags([c.text for c in clamped_cues], brief.title, medical=False)
    hashtags = hashtags_from([ch.title for ch in brief.chapters], brief.title, spoken_parts, medical=False)
    metadata_payload = {
        "title": brief.title,
        "description": "\n\n".join(desc_sections)[:4800],
        "tags": tags,
        "hashtags": hashtags,
        "kind": "video" if brief.aspect_ratio == "16:9" else "short",
        "chapters": [
            {"start_ms": c["start_ms"], "duration_ms": c["duration_ms"], "key": c["key"], "title": c["title"]}
            for c in chapter_records
        ],
        "sources": brief.model_dump(mode="json")["sources"],
        "contains_synthetic_media": channel.disclosures.synthetic_media,
        "made_for_kids": channel.disclosures.made_for_kids,
        "source": "fallback",
    }
    _write_json_atomic(episode_dir / "metadata.json", metadata_payload)

    output_sha = _sha256_path(out_mp4)
    verification = verify_package(
        episode_dir,
        width=width,
        height=height,
        min_duration_s=brief.min_duration_s,
        max_duration_s=brief.max_duration_s,
        script_text=full_spoken_script,
        expected_sha256=output_sha,
    )
    _write_json_atomic(episode_dir / "verification.json", verification)
    if not verification["ok"]:
        failed = [c for c in verification["checks"] if not c["ok"]]
        raise PilotError(f"longform pilot verification failed: {failed}")

    verify_summary: dict[str, Any] = {
        "ok": True,
        "width": width,
        "height": height,
        "orientation": "landscape" if width > height else ("vertical" if height > width else "square"),
        "aspect_ratio": brief.aspect_ratio,
        "fps": fps,
        "duration_ms": total_duration_ms,
        "video_codec": "h264",
        "audio_codec": "aac",
        "pix_fmt": "yuv420p",
        "size_bytes": out_mp4.stat().st_size,
        "sha256": output_sha,
        "longform": brief.aspect_ratio == "16:9" or total_duration_ms >= 120_000,
        "chapters": len(chapter_records),
        "captions": len(clamped_cues),
        "title": brief.title,
        "verification": verification,
    }
    if plan is not None:
        verify_summary["plan"] = plan.name
        verify_summary["max_video_seconds"] = plan.max_video_seconds
    _write_json_atomic(episode_dir / "verify.json", verify_summary)
    if on_progress is not None:
        on_progress(1.0, "verified")

    artifact_names = (
        "output.mp4",
        "captions.srt",
        "captions.vtt",
        "timeline.json",
        "metadata.json",
        "verification.json",
        "verify.json",
    )
    artifacts = {
        name: {
            "sha256": _sha256_path(episode_dir / name),
            "bytes": (episode_dir / name).stat().st_size,
        }
        for name in artifact_names
        if (episode_dir / name).is_file()
    }

    degraded = [
        f"{num_chapters}/{num_chapters} chapter visuals use deterministic studio cards, not live footage",
        "narration uses offline deterministic cadence synthesis, not Kokoro",
        "metadata uses deterministic chaptered template without external LLM calls",
    ]
    manifest: dict[str, Any] = {
        "package_version": PACKAGE_VERSION,
        "built_at": started_at.isoformat(),
        "channel": {
            "slug": channel_slug,
            "name": channel_slug,
            "format": channel.format,
            "config": channel.model_dump(mode="json"),
        },
        "brief": brief.model_dump(mode="json"),
        "narrated_script": full_spoken_script,
        "chapters": chapter_records,
        "chapter_reuse": chapter_reuse,
        "artifacts": artifacts,
        "costs": {"estimated_usd": 0.0, "actual_usd": 0.0, "paid_calls": []},
        "verification": {
            "ok": verification["ok"],
            "file": "verification.json",
            "duration_s": verification["duration_s"],
            "sha256": verification["sha256"],
        },
        "degraded": degraded,
        "review": {
            "required": True,
            "publish_ready": False,
            "reasons": ["pilot packages are always reviewed by a person before publication", *degraded],
        },
        "publish_ready": False,
    }
    _write_json_atomic(episode_dir / "package.json", manifest)
    return manifest


def build_vertical_derivative(
    episode_dir: Path,
    out_short_dir: Path,
    *,
    chapter_key: str | None = None,
    fps: int = 30,
    timeout_s: int = 240,
) -> dict[str, Any]:
    """Build a coherent standalone 1080x1920 vertical Short derivative from a verified long-form episode."""
    if type(fps) is not int or fps not in (24, 25, 30, 60):
        raise ValueError("fps must be one of (24, 25, 30, 60)")

    episode_dir = Path(episode_dir)
    pkg_path = episode_dir / "package.json"
    if not pkg_path.is_file():
        raise PilotError(f"missing package.json in {episode_dir}")
    try:
        parent_manifest = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PilotError(f"unreadable package.json in {episode_dir}") from exc

    if not parent_manifest.get("verification", {}).get("ok"):
        raise PilotError("parent episode failed verification")

    parent_mp4 = episode_dir / "output.mp4"
    expected_parent_sha = parent_manifest.get("artifacts", {}).get("output.mp4", {}).get("sha256")
    if not parent_mp4.is_file() or not expected_parent_sha:
        raise PilotError("parent episode output.mp4 is missing")
    parent_sha = _sha256_path(parent_mp4)
    if parent_sha != expected_parent_sha:
        raise PilotError("parent episode output.mp4 checksum mismatch")

    channel = ChannelConfig.model_validate(parent_manifest["channel"]["config"])
    brief = LongformPilotBrief.model_validate(parent_manifest["brief"])

    if chapter_key is not None:
        matched = [(i, ch) for i, ch in enumerate(brief.chapters) if ch.key == chapter_key]
        if not matched:
            raise PilotError(f"chapter_key {chapter_key!r} not found in parent brief")
        ch_idx, selected_ch = matched[0]
    else:
        highlighted = [(i, ch) for i, ch in enumerate(brief.chapters) if ch.highlight_for_short]
        ch_idx, selected_ch = highlighted[0] if highlighted else (0, brief.chapters[0])

    base_spoken = script_text_spoken(selected_ch.script).strip()
    if SHORT_CLOSING_POINTER.lower() not in base_spoken.lower():
        short_spoken = f"{base_spoken} {SHORT_CLOSING_POINTER}".strip()
    else:
        short_spoken = base_spoken

    speed = channel.speed or 1.0
    words = re.findall(r"[A-Za-z0-9']+", short_spoken)
    est_s = max(12.0, len(words) / (2.5 * max(0.7, speed)) + 2.0)
    if selected_ch.target_duration_s is not None:
        est_s = selected_ch.target_duration_s
    clamped_s = min(float(SHORTS_MAX_S - 2), max(12.0, est_s))
    frames = max(int(math.ceil(11.0 * fps)), round(clamped_s * fps))
    short_duration_ms = round(frames * 1000.0 / fps)

    short_width, short_height = ASPECT_DIMENSIONS["9:16"]
    out_short_dir = Path(out_short_dir)
    out_short_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(UTC)

    cues = _build_chapter_cues(short_spoken, short_duration_ms, landscape=False)
    base_canvas = _render_chapter_base_canvas(
        width=short_width,
        height=short_height,
        chapter_index=ch_idx,
        total_chapters=len(brief.chapters),
        episode_title=brief.title,
        chapter_title=selected_ch.title,
        visual_heading=selected_ch.visual_heading or brief.title,
        accent_hex=selected_ch.accent_hex,
        short_derivative=True,
    )
    short_mp4 = out_short_dir / "output.mp4"
    _render_segment_mp4(
        base_canvas=base_canvas,
        cues=cues,
        spoken_script=short_spoken,
        duration_ms=short_duration_ms,
        accent_hex=selected_ch.accent_hex,
        fps=fps,
        out_mp4=short_mp4,
        timeout_s=timeout_s,
    )

    actual_dur_ms = _probe_duration_ms(short_mp4)
    max_end_ms = max(200, actual_dur_ms - 40)
    clamped_cues = [
        Cue(c.text, c.start_ms, max(1, min(max_end_ms, c.start_ms + c.duration_ms) - c.start_ms))
        for c in cues
        if c.start_ms < max_end_ms
    ]
    _write_text_atomic(out_short_dir / "captions.srt", to_srt(clamped_cues))
    _write_text_atomic(out_short_dir / "captions.vtt", to_vtt(clamped_cues))

    _write_json_atomic(
        out_short_dir / "timeline.json",
        {
            "version": "1",
            "width": short_width,
            "height": short_height,
            "fps": fps,
            "duration_ms": actual_dur_ms,
            "derived_from_chapter": selected_ch.key,
            "parent_episode_sha256": parent_sha,
        },
    )

    short_title = f"{selected_ch.title} — {brief.title}"[:100]
    desc_parts = [
        f"{selected_ch.title}. {SHORT_CLOSING_POINTER} ({brief.title}).",
    ]
    notice = channel.disclosures.description_notice.strip()
    if notice:
        desc_parts.append(notice)

    short_tags = transcript_tags([c.text for c in clamped_cues], short_title, medical=False)
    short_hashtags = hashtags_from([selected_ch.title, "shorts"], short_title, [short_spoken], medical=False)
    _write_json_atomic(
        out_short_dir / "metadata.json",
        {
            "title": short_title,
            "description": "\n\n".join(desc_parts)[:4800],
            "tags": short_tags,
            "hashtags": short_hashtags,
            "kind": "short",
            "chapters": [],
            "parent_episode_sha256": parent_sha,
            "derived_from_chapter": selected_ch.key,
            "contains_synthetic_media": channel.disclosures.synthetic_media,
            "made_for_kids": channel.disclosures.made_for_kids,
            "source": "fallback",
        },
    )

    short_sha = _sha256_path(short_mp4)
    verification = verify_package(
        out_short_dir,
        width=short_width,
        height=short_height,
        min_duration_s=10,
        max_duration_s=SHORTS_MAX_S,
        script_text=short_spoken,
        expected_sha256=short_sha,
    )
    _write_json_atomic(out_short_dir / "verification.json", verification)
    if not verification["ok"]:
        failed = [c for c in verification["checks"] if not c["ok"]]
        raise PilotError(f"vertical derivative verification failed: {failed}")

    artifact_names = (
        "output.mp4",
        "captions.srt",
        "captions.vtt",
        "timeline.json",
        "metadata.json",
        "verification.json",
    )
    artifacts = {
        name: {
            "sha256": _sha256_path(out_short_dir / name),
            "bytes": (out_short_dir / name).stat().st_size,
        }
        for name in artifact_names
        if (out_short_dir / name).is_file()
    }
    degraded = [
        "vertical Short visual uses deterministic portrait card layout, not live footage",
        "narration uses offline deterministic cadence synthesis, not Kokoro",
    ]
    short_manifest: dict[str, Any] = {
        "package_version": PACKAGE_VERSION,
        "built_at": started_at.isoformat(),
        "parent_episode_sha256": parent_sha,
        "derived_from_chapter": selected_ch.key,
        "channel": parent_manifest["channel"],
        "brief": {
            "series": brief.series,
            "title": short_title,
            "chapter": selected_ch.model_dump(mode="json"),
        },
        "narrated_script": short_spoken,
        "artifacts": artifacts,
        "costs": {"estimated_usd": 0.0, "actual_usd": 0.0, "paid_calls": []},
        "verification": {
            "ok": verification["ok"],
            "file": "verification.json",
            "duration_s": verification["duration_s"],
            "sha256": verification["sha256"],
        },
        "degraded": degraded,
        "review": {
            "required": True,
            "publish_ready": False,
            "reasons": ["pilot packages are always reviewed by a person before publication", *degraded],
        },
        "publish_ready": False,
    }
    _write_json_atomic(out_short_dir / "package.json", short_manifest)
    return short_manifest
