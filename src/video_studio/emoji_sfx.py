"""Paired emoji + procedural SFX detection and video enhancement (G80).

Ported from Aividio's ``EmojiSFXEngine`` onto Video Studio's native building blocks:
- Visual badges render via ``video_studio.caption_styles.draw_icon`` onto RGBA PNGs composited with
  FFmpeg ``concat`` overlay (zero emoji-font / ``drawtext`` dependency).
- Sound cues synthesize deterministically offline via ``video_studio.film_sfx`` (zero third-party
  audio assets) and mix cleanly into the video's audio stream.
- Emoji and SFX switches are completely independent (``emojis=True/False``, ``sfx=True/False``),
  with per-cue cooldown deduplication and budget caps.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw

from video_studio import caption_styles as cs
from video_studio import edit_ops as eo
from video_studio import film_sfx
from video_studio.proc import run_bounded
from video_studio.render import RenderError, _ffmpeg, _threads, probe

EmojiPosition = Literal["top-right", "top-left", "center"]
EMOJI_POSITIONS: tuple[EmojiPosition, ...] = ("top-right", "top-left", "center")

# Keyword -> (Studio vector icon kind in caption_styles.draw_icon, Unicode emoji label)
# Covers Aividio's full EMOJI_MAP categories mapped to crisp built-in vector icons.
EMOJI_KEYWORD_MAP: dict[str, tuple[str, str]] = {
    # Money & Finance
    "money": ("money", "\U0001f4b0"),
    "dollar": ("money", "\U0001f4b5"),
    "rich": ("money", "\U0001f911"),
    "cash": ("money", "\U0001f4b8"),
    "profit": ("money", "\U0001f4b0"),
    "revenue": ("money", "\U0001f4b0"),
    "income": ("money", "\U0001f4b5"),
    "invest": ("money", "\U0001f4b0"),
    "stock": ("up", "\U0001f4c8"),
    "crypto": ("money", "\U0001f4b0"),
    "bitcoin": ("money", "\U0001f4b0"),
    "bank": ("money", "\U0001f3e6"),
    "price": ("money", "\U0001f4b2"),
    "expensive": ("money", "\U0001f4b8"),
    "cheap": ("money", "\U0001f4b5"),
    # Fire & Excitement
    "fire": ("flame", "\U0001f525"),
    "hot": ("flame", "\U0001f525"),
    "amazing": ("flame", "\U0001f525"),
    "awesome": ("flame", "\U0001f525"),
    "incredible": ("flame", "\U0001f525"),
    "insane": ("flame", "\U0001f525"),
    "viral": ("flame", "\U0001f525"),
    "trending": ("flame", "\U0001f525"),
    "epic": ("flame", "\U0001f525"),
    # Love & Emotion
    "love": ("heart", "\u2764\ufe0f"),
    "heart": ("heart", "\u2764\ufe0f"),
    "favorite": ("heart", "\u2764\ufe0f"),
    "passion": ("heart", "\u2764\ufe0f"),
    "beautiful": ("heart", "\u2764\ufe0f"),
    # Brain & Intelligence
    "brain": ("bulb", "\U0001f9e0"),
    "smart": ("bulb", "\U0001f9e0"),
    "think": ("bulb", "\U0001f914"),
    "idea": ("bulb", "\U0001f4a1"),
    "strategy": ("bulb", "\U0001f9e0"),
    "genius": ("bulb", "\U0001f9e0"),
    "learn": ("bulb", "\U0001f4da"),
    "knowledge": ("bulb", "\U0001f4da"),
    "education": ("bulb", "\U0001f393"),
    # Warning & Danger
    "warning": ("warning", "\u26a0\ufe0f"),
    "danger": ("warning", "\U0001f6a8"),
    "risk": ("warning", "\u26a0\ufe0f"),
    "careful": ("warning", "\u26a0\ufe0f"),
    "caution": ("warning", "\u26a0\ufe0f"),
    "alert": ("warning", "\U0001f6a8"),
    # Surprise & Shock
    "wow": ("bolt", "\U0001f631"),
    "shocked": ("bolt", "\U0001f631"),
    "crazy": ("bolt", "\U0001f92f"),
    "mind": ("bulb", "\U0001f92f"),
    "unbelievable": ("bolt", "\U0001f631"),
    "surprise": ("star", "\U0001f631"),
    "mindblowing": ("bolt", "\U0001f92f"),
    # Humor
    "laugh": ("star", "\U0001f602"),
    "funny": ("star", "\U0001f602"),
    "joke": ("star", "\U0001f602"),
    "hilarious": ("star", "\U0001f923"),
    "lol": ("star", "\U0001f602"),
    # Pointing & Direction
    "point": ("star", "\U0001f449"),
    "this": ("star", "\U0001f446"),
    "look": ("question", "\U0001f440"),
    "watch": ("question", "\U0001f440"),
    "see": ("question", "\U0001f440"),
    "here": ("star", "\U0001f449"),
    # Status
    "check": ("check", "\u2705"),
    "correct": ("check", "\u2705"),
    "yes": ("check", "\u2705"),
    "right": ("check", "\u2705"),
    "true": ("check", "\u2705"),
    "done": ("check", "\u2705"),
    "wrong": ("warning", "\u274c"),
    "false": ("warning", "\u274c"),
    "no": ("warning", "\u274c"),
    "bad": ("warning", "\u274c"),
    "mistake": ("warning", "\u274c"),
    "error": ("warning", "\u274c"),
    # Numbers & Lists
    "number": ("star", "\U0001f522"),
    "list": ("check", "\U0001f4cb"),
    "step": ("check", "\U0001f4cb"),
    "tip": ("bulb", "\U0001f4cb"),
    "rule": ("check", "\U0001f4cb"),
    "hack": ("bolt", "\U0001f4cb"),
    # Secret & Quiet
    "secret": ("question", "\U0001f92b"),
    "quiet": ("question", "\U0001f92b"),
    "hidden": ("question", "\U0001f92b"),
    "trick": ("bulb", "\U0001f92b"),
    "loophole": ("bulb", "\U0001f92b"),
    # Time
    "time": ("clock", "\u23f0"),
    "clock": ("clock", "\U0001f550"),
    "fast": ("clock", "\u23f0"),
    "quick": ("clock", "\u23f0"),
    "hurry": ("clock", "\u23f0"),
    "deadline": ("clock", "\u23f0"),
    # Growth & Charts
    "growth": ("up", "\U0001f4c8"),
    "up": ("up", "\U0001f4c8"),
    "increase": ("up", "\U0001f4c8"),
    "rise": ("up", "\U0001f4c8"),
    "boost": ("up", "\U0001f4c8"),
    "grow": ("up", "\U0001f4c8"),
    "down": ("warning", "\U0001f4c9"),
    "decrease": ("warning", "\U0001f4c9"),
    "drop": ("warning", "\U0001f4c9"),
    "fall": ("warning", "\U0001f4c9"),
    "decline": ("warning", "\U0001f4c9"),
    "crash": ("warning", "\U0001f4c9"),
    # Celebration
    "win": ("star", "\U0001f3c6"),
    "success": ("check", "\U0001f3c6"),
    "champion": ("star", "\U0001f3c6"),
    "celebrate": ("star", "\U0001f389"),
    "party": ("star", "\U0001f389"),
    "congratulations": ("star", "\U0001f389"),
    # Work & Technology
    "work": ("bulb", "\U0001f4bc"),
    "business": ("money", "\U0001f4bc"),
    "tool": ("bolt", "\U0001f527"),
    "build": ("bolt", "\U0001f527"),
    "create": ("bulb", "\U0001f3a8"),
    "design": ("bulb", "\U0001f3a8"),
    "computer": ("bolt", "\U0001f4bb"),
    "phone": ("bolt", "\U0001f4f1"),
    "app": ("bolt", "\U0001f4f1"),
    "website": ("globe", "\U0001f4bb"),
    "software": ("bolt", "\U0001f4bb"),
    "ai": ("bulb", "\U0001f916"),
    "robot": ("bulb", "\U0001f916"),
    # Food
    "food": ("heart", "\U0001f354"),
    "eat": ("heart", "\U0001f37d\ufe0f"),
    "coffee": ("heart", "\u2615"),
    "pizza": ("heart", "\U0001f355"),
    # Misc
    "world": ("globe", "\U0001f30d"),
    "earth": ("globe", "\U0001f30d"),
    "global": ("globe", "\U0001f30d"),
    "rocket": ("up", "\U0001f680"),
    "launch": ("up", "\U0001f680"),
    "start": ("up", "\U0001f680"),
    "power": ("bolt", "\u26a1"),
    "energy": ("bolt", "\u26a1"),
    "electric": ("bolt", "\u26a1"),
    "star": ("star", "\u2b50"),
    "best": ("star", "\u2b50"),
    "top": ("star", "\u2b50"),
    "key": ("bulb", "\U0001f511"),
    "unlock": ("bulb", "\U0001f511"),
    "access": ("bulb", "\U0001f511"),
    "target": ("star", "\U0001f3af"),
    "goal": ("star", "\U0001f3af"),
    "focus": ("star", "\U0001f3af"),
}

# Keyword -> Aividio SFX semantic name (all mapped in video_studio.film_sfx)
SFX_KEYWORD_MAP: dict[str, str] = {
    "money": "cash",
    "dollar": "cash",
    "cash": "cash",
    "profit": "cash",
    "revenue": "cash",
    "but": "transition",
    "however": "transition",
    "meanwhile": "transition",
    "instead": "transition",
    "secret": "reveal",
    "truth": "reveal",
    "reveal": "reveal",
    "first": "pop",
    "second": "pop",
    "third": "pop",
    "one": "pop",
    "two": "pop",
    "three": "pop",
    "tip": "pop",
    "step": "pop",
    "hack": "pop",
    "success": "success",
    "win": "success",
    "won": "success",
    "fail": "fail",
    "mistake": "fail",
    "wrong": "fail",
    "important": "emphasis",
    "key": "emphasis",
    "remember": "emphasis",
    "crucial": "emphasis",
    "typing": "typing",
    "code": "typing",
}

_STRIP_CHARS = ".,!?;:'\"()-[]{}<>/"


@dataclass(frozen=True)
class EmojiCue:
    """One timed emoji/icon overlay cue."""

    word: str
    icon: str
    emoji: str
    start_ms: int
    end_ms: int
    position: EmojiPosition = "top-right"
    paired_sfx: str | None = None


@dataclass(frozen=True)
class SfxCue:
    """One timed procedural SFX cue."""

    word: str
    sfx_name: str
    canonical_sfx: str
    start_ms: int
    volume: float = 0.6
    paired_icon: str | None = None


@dataclass(frozen=True)
class EmojiSfxPlan:
    """Combined detection result with independent emoji & SFX cue lists."""

    emoji_cues: tuple[EmojiCue, ...] = ()
    sfx_cues: tuple[SfxCue, ...] = ()

    @property
    def paired_count(self) -> int:
        return sum(1 for c in self.emoji_cues if c.paired_sfx is not None)


@dataclass(frozen=True)
class EmojiSfxResult:
    """Verified output of applying emoji and/or SFX cues to a video."""

    output_path: Path
    plan: EmojiSfxPlan
    width: int
    height: int
    duration_ms: int
    has_audio: bool
    applied_emojis: int
    applied_sfx: int
    details: dict[str, Any] = field(default_factory=dict)


def normalize_words(words: Sequence[eo.Word | Mapping[str, Any]]) -> list[eo.Word]:
    """Accept Studio ``edit_ops.Word`` instances OR legacy Whisper ``{word, start, end}`` dicts."""
    out: list[eo.Word] = []
    for item in words:
        if isinstance(item, eo.Word):
            out.append(item)
            continue
        if not isinstance(item, Mapping):
            raise TypeError(f"unsupported word entry {type(item).__name__}")
        text = str(item.get("text") if "text" in item else item.get("word") or "").strip()
        if not text:
            continue
        if "start_ms" in item and "end_ms" in item:
            start_ms = max(0, int(item["start_ms"]))
            end_ms = max(start_ms + 50, int(item["end_ms"]))
        else:
            start_s = float(item.get("start", 0.0))
            end_s = float(item.get("end", start_s + 0.35))
            start_ms = max(0, int(round(start_s * 1000.0)))
            end_ms = max(start_ms + 50, int(round(end_s * 1000.0)))
        out.append(eo.Word(text=text, start_ms=start_ms, end_ms=end_ms))
    return out


_ICON_DEFAULT_EMOJI: dict[str, str] = {
    "flame": "\U0001f525",
    "money": "\U0001f4b0",
    "heart": "\u2764\ufe0f",
    "bolt": "\u26a1",
    "star": "\u2b50",
    "check": "\u2705",
    "clock": "\u23f0",
    "up": "\U0001f4c8",
    "question": "\u2753",
    "warning": "\u26a0\ufe0f",
    "bulb": "\U0001f4a1",
    "globe": "\U0001f30d",
}


def _lookup_emoji_icon(token: str) -> tuple[str, str] | None:
    """Resolve *token* via the shared Studio icon map plus Aividio emoji triggers."""
    shared_icon = cs.icon_for(token)
    entry = EMOJI_KEYWORD_MAP.get(token)
    if entry is not None:
        return (shared_icon or entry[0], entry[1])
    if shared_icon is not None:
        return (shared_icon, _ICON_DEFAULT_EMOJI.get(shared_icon, "\u2b50"))
    return None


def _clean_token(text: str) -> str:
    return text.lower().strip(_STRIP_CHARS)


def detect_paired_cues(
    words: Sequence[eo.Word | Mapping[str, Any]],
    *,
    emojis: bool = True,
    sfx: bool = True,
    max_emojis: int = 20,
    max_sfx: int = 15,
    emoji_cooldown_ms: int = 3000,
    sfx_cooldown_ms: int = 4000,
    sfx_volume: float = 0.6,
    emoji_display_ms: int = 1200,
) -> EmojiSfxPlan:
    """Detect paired emoji and SFX cues from word timestamps with independent switches and cooldowns."""
    normalized = normalize_words(words)
    if not normalized or (not emojis and not sfx):
        return EmojiSfxPlan()

    emoji_cues: list[EmojiCue] = []
    sfx_cues: list[SfxCue] = []
    recent_emoji_ms: dict[str, int] = {}
    recent_sfx_ms: dict[str, int] = {}
    vol = max(0.05, min(1.0, float(sfx_volume)))

    for w in normalized:
        token = _clean_token(w.text)
        if not token:
            continue

        icon_entry = _lookup_emoji_icon(token) if emojis else None
        sfx_name = SFX_KEYWORD_MAP.get(token) if sfx else None

        emitted_sfx: str | None = None
        if sfx_name is not None and len(sfx_cues) < max_sfx:
            last_sfx = recent_sfx_ms.get(sfx_name, -sfx_cooldown_ms - 1)
            if w.start_ms - last_sfx >= sfx_cooldown_ms:
                canonical = film_sfx.normalize_sfx_name(sfx_name)
                sfx_cues.append(
                    SfxCue(
                        word=token,
                        sfx_name=sfx_name,
                        canonical_sfx=canonical,
                        start_ms=w.start_ms,
                        volume=vol,
                        paired_icon=icon_entry[0] if icon_entry is not None else None,
                    )
                )
                recent_sfx_ms[sfx_name] = w.start_ms
                emitted_sfx = sfx_name

        if icon_entry is not None and len(emoji_cues) < max_emojis:
            icon_kind, emoji_char = icon_entry
            last_em = recent_emoji_ms.get(emoji_char, -emoji_cooldown_ms - 1)
            if w.start_ms - last_em >= emoji_cooldown_ms:
                pos = EMOJI_POSITIONS[len(emoji_cues) % len(EMOJI_POSITIONS)]
                end_ms = max(w.end_ms, w.start_ms + emoji_display_ms)
                emoji_cues.append(
                    EmojiCue(
                        word=token,
                        icon=icon_kind,
                        emoji=emoji_char,
                        start_ms=w.start_ms,
                        end_ms=end_ms,
                        position=pos,
                        paired_sfx=emitted_sfx,
                    )
                )
                recent_emoji_ms[emoji_char] = w.start_ms

    return EmojiSfxPlan(emoji_cues=tuple(emoji_cues), sfx_cues=tuple(sfx_cues))


def render_emoji_overlay_png(
    cue: EmojiCue,
    width: int,
    height: int,
    out_png: Path,
) -> Path:
    """Render a transparent RGBA frame with a crisp vector badge for *cue* at its target corner/center."""
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    icon_size = max(48, int(round(min(width, height) * 0.13)))
    icon_img = cs.draw_icon(cue.icon, icon_size)

    pad = max(12, icon_size // 6)
    badge_size = icon_size + pad * 2
    badge = Image.new("RGBA", (badge_size, badge_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(badge)
    draw.ellipse([0, 0, badge_size - 1, badge_size - 1], fill=(16, 18, 28, 195), outline=(255, 255, 255, 110), width=3)
    badge.alpha_composite(icon_img, (pad, pad))

    margin_x = max(24, int(round(width * 0.06)))
    margin_y = max(36, int(round(height * 0.10)))
    if cue.position == "top-right":
        x, y = width - badge_size - margin_x, margin_y
    elif cue.position == "top-left":
        x, y = margin_x, margin_y
    else:
        x = (width - badge_size) // 2
        y = max(margin_y, int(round(height * 0.28)) - badge_size // 2)

    canvas.alpha_composite(badge, (max(0, x), max(0, y)))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png, format="PNG")
    return out_png


def _build_emoji_concat(
    cues: Sequence[EmojiCue],
    duration_ms: int,
    width: int,
    height: int,
    work_dir: Path,
) -> tuple[Path, int]:
    """Build an FFmpeg ``concat`` overlay image sequence for non-overlapping cue display windows."""
    work_dir.mkdir(parents=True, exist_ok=True)
    blank_png = work_dir / "blank.png"
    Image.new("RGBA", (width, height), (0, 0, 0, 0)).save(blank_png, format="PNG")

    # Sort cues and clamp overlaps so the concat timeline is strictly monotonic.
    ordered = sorted(cues, key=lambda c: c.start_ms)
    segments: list[tuple[Path, float]] = []
    applied_count = 0
    cursor_ms = 0
    for idx, cue in enumerate(ordered):
        if cue.start_ms >= duration_ms:
            continue
        start_ms = max(cursor_ms, min(duration_ms, cue.start_ms))
        end_ms = min(duration_ms, cue.end_ms)
        if idx + 1 < len(ordered):
            end_ms = min(end_ms, max(start_ms + 120, ordered[idx + 1].start_ms))
        if end_ms <= start_ms:
            continue
        if start_ms > cursor_ms:
            segments.append((blank_png, (start_ms - cursor_ms) / 1000.0))
        cue_png = render_emoji_overlay_png(cue, width, height, work_dir / f"cue_{idx:03d}.png")
        segments.append((cue_png, (end_ms - start_ms) / 1000.0))
        cursor_ms = end_ms
        applied_count += 1
    if cursor_ms < duration_ms:
        segments.append((blank_png, (duration_ms - cursor_ms) / 1000.0))
    if not segments:
        segments.append((blank_png, max(0.1, duration_ms / 1000.0)))

    concat_path = work_dir / "emoji_overlays.txt"
    lines = ["ffconcat version 1.0"]
    for img_path, dur_s in segments:
        escaped = str(img_path).replace("'", r"'\''")
        lines.append(f"file '{escaped}'")
        lines.append(f"duration {max(0.033, dur_s):.4f}")
    # Repeat final frame per ffmpeg concat demuxer contract
    last_escaped = str(segments[-1][0]).replace("'", r"'\''")
    lines.append(f"file '{last_escaped}'")
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return concat_path, applied_count


def _probe_video(path: Path) -> tuple[int, int, int, bool]:
    info = probe(path)
    streams = info.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        raise RenderError(f"no video stream in {path}")
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    width = int(vstream["width"])
    height = int(vstream["height"])
    fmt = info.get("format") or {}
    dur_s = float(fmt.get("duration") or vstream.get("duration") or 0.0)
    duration_ms = max(100, int(round(dur_s * 1000.0)))
    return width, height, duration_ms, astream is not None


SUPPORTED_OUTPUT_CONTAINERS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v"})


def validate_output_container(output_path: Path | str) -> Path:
    """Validate that *output_path* uses an MP4-compatible container for H.264/AAC output."""
    dst = Path(output_path)
    suffix = dst.suffix.lower()
    if suffix not in SUPPORTED_OUTPUT_CONTAINERS:
        allowed = ", ".join(sorted(SUPPORTED_OUTPUT_CONTAINERS))
        raise ValueError(f"unsupported output container {dst.suffix or '(none)'!r}; use one of {allowed}")
    return dst


def _check_output(src: Path, dst: Path, overwrite: bool) -> None:
    if dst.exists() and dst.samefile(src):
        raise ValueError("output must be different from the input video")
    if not overwrite and os.path.lexists(dst):
        raise FileExistsError(f"output already exists: {dst} (pass --overwrite to replace it)")


def _copy_new(src: Path, dst: Path) -> None:
    """Copy to a path that must not exist yet, leaving nothing behind when the copy fails."""
    with src.open("rb") as reader, dst.open("xb") as writer:
        try:
            shutil.copyfileobj(reader, writer)
        except BaseException:
            dst.unlink(missing_ok=True)
            raise


@contextmanager
def _atomic_output(src: Path, dst: Path, overwrite: bool) -> Iterator[Path]:
    """Publish the completed sibling file only after rechecking the original input."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.stem}_", suffix=dst.suffix, dir=str(dst.parent))
    os.close(fd)
    tmp_dst = Path(tmp_name)
    try:
        yield tmp_dst
        _check_output(src, dst, overwrite)
        if overwrite:
            os.replace(tmp_dst, dst)
        else:
            # Also protect a destination created after the preflight check.
            try:
                os.link(tmp_dst, dst)
            except FileExistsError:
                raise
            except OSError:  # exFAT and some network drives have no hard links
                _copy_new(tmp_dst, dst)
    finally:
        tmp_dst.unlink(missing_ok=True)


def _atomic_publish(staged: Path, dst: Path, *, src: Path, overwrite: bool) -> None:
    with _atomic_output(src, dst, overwrite) as tmp:
        shutil.copy2(staged, tmp)


def enhance_video_emoji_sfx(
    video_path: Path | str,
    words: Sequence[eo.Word | Mapping[str, Any]],
    output_path: Path | str,
    *,
    overwrite: bool = False,
    emojis: bool = True,
    sfx: bool = True,
    max_emojis: int = 20,
    max_sfx: int = 15,
    emoji_cooldown_ms: int = 3000,
    sfx_cooldown_ms: int = 4000,
    sfx_volume: float = 0.6,
    timeout_s: int = 300,
) -> EmojiSfxResult:
    """Detect and apply paired emoji overlays and procedural SFX cues to an existing video."""
    src = Path(video_path)
    dst = validate_output_container(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video file not found: {src}")
    _check_output(src, dst, overwrite)

    width, height, duration_ms, has_audio = _probe_video(src)
    plan = detect_paired_cues(
        words,
        emojis=emojis,
        sfx=sfx,
        max_emojis=max_emojis,
        max_sfx=max_sfx,
        emoji_cooldown_ms=emoji_cooldown_ms,
        sfx_cooldown_ms=sfx_cooldown_ms,
        sfx_volume=sfx_volume,
    )

    active_emoji_cues = tuple(c for c in plan.emoji_cues if 0 <= c.start_ms < duration_ms and c.end_ms > c.start_ms)
    active_sfx_cues = tuple(c for c in plan.sfx_cues if 0 <= c.start_ms < duration_ms)

    if not active_emoji_cues and not active_sfx_cues:
        _atomic_publish(src, dst, src=src, overwrite=overwrite)
        return EmojiSfxResult(
            output_path=dst,
            plan=plan,
            width=width,
            height=height,
            duration_ms=duration_ms,
            has_audio=has_audio,
            applied_emojis=0,
            applied_sfx=0,
            details={"passthrough": True},
        )

    applied_emojis = 0
    applied_sfx = 0
    with tempfile.TemporaryDirectory(prefix="vs_emoji_sfx_") as tmp:
        work = Path(tmp)
        ffmpeg = _ffmpeg()
        cmd: list[str] = [ffmpeg, "-hide_banner", "-y", "-i", str(src)]
        next_idx = 1
        emoji_idx: int | None = None
        sfx_idx: int | None = None

        if active_emoji_cues:
            concat, applied_emojis = _build_emoji_concat(
                active_emoji_cues, duration_ms, width, height, work / "overlays"
            )
            if applied_emojis > 0:
                cmd += ["-f", "concat", "-safe", "0", "-i", str(concat)]
                emoji_idx = next_idx
                next_idx += 1

        if active_sfx_cues:
            events = [(c.start_ms / 1000.0, c.canonical_sfx, c.volume) for c in active_sfx_cues]
            samples = film_sfx.mix_sfx_events(events, duration_ms / 1000.0)
            sfx_wav = film_sfx.write_wav(samples, work / "sfx_bed.wav")
            cmd += ["-i", str(sfx_wav)]
            sfx_idx = next_idx
            next_idx += 1
            applied_sfx = len(active_sfx_cues)

        if emoji_idx is None and sfx_idx is None:
            _atomic_publish(src, dst, src=src, overwrite=overwrite)
            return EmojiSfxResult(
                output_path=dst,
                plan=plan,
                width=width,
                height=height,
                duration_ms=duration_ms,
                has_audio=has_audio,
                applied_emojis=0,
                applied_sfx=0,
                details={"passthrough": True},
            )

        filter_parts: list[str] = []
        v_map = "0:v:0"
        if emoji_idx is not None:
            filter_parts.append(f"[0:v:0][{emoji_idx}:v:0]overlay=0:0:shortest=1:eof_action=pass[vout]")
            v_map = "[vout]"

        a_map: str | None = "0:a:0" if has_audio else None
        if sfx_idx is not None:
            if has_audio:
                filter_parts.append(
                    f"[0:a:0][{sfx_idx}:a:0]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
                )
                a_map = "[aout]"
            else:
                a_map = f"{sfx_idx}:a:0"

        if filter_parts:
            cmd += ["-filter_complex", ";".join(filter_parts)]

        cmd += ["-map", v_map]
        if a_map is not None:
            cmd += ["-map", a_map]

        if emoji_idx is not None:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        else:
            cmd += ["-c:v", "copy"]

        if a_map is not None:
            if sfx_idx is not None:
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "44100"]
            else:
                cmd += ["-c:a", "copy"]
        else:
            cmd += ["-an"]

        staged_out = work / f"enhanced{dst.suffix.lower()}"
        cmd += [*_threads(), "-movflags", "+faststart", "-shortest", str(staged_out)]
        res = run_bounded(cmd, timeout=timeout_s)
        if res.returncode != 0:
            raise RenderError(f"emoji/sfx render failed: {res.stderr.decode(errors='replace')[-400:]}")
        out_w, out_h, out_dur_ms, out_audio = _probe_video(staged_out)
        _atomic_publish(staged_out, dst, src=src, overwrite=overwrite)

    return EmojiSfxResult(
        output_path=dst,
        plan=plan,
        width=out_w,
        height=out_h,
        duration_ms=out_dur_ms,
        has_audio=out_audio,
        applied_emojis=applied_emojis,
        applied_sfx=applied_sfx,
        details={"paired_cues": plan.paired_count},
    )


__all__ = [
    "EMOJI_KEYWORD_MAP",
    "EMOJI_POSITIONS",
    "SFX_KEYWORD_MAP",
    "EmojiCue",
    "EmojiPosition",
    "EmojiSfxPlan",
    "EmojiSfxResult",
    "SfxCue",
    "detect_paired_cues",
    "enhance_video_emoji_sfx",
    "normalize_words",
    "render_emoji_overlay_png",
]
