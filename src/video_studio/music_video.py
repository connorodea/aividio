"""Music videos with librosa (ISC) beat-aligned scene cuts and ASR-timed lyric captions (VS-10-010).

Design invariants:
- Audio rights: only rights-attested tenant media library music items (`POST /v1/media`,
  `category="music"`, validated `RightsAttestation`) or licensed tracks from the configured
  server effects library (`VS_EFFECTS_DIR`) are accepted. Unattested or copyrighted external
  audio is rejected.
- Beat sync: uses `video_studio.tools.beats.analyze_audio` (librosa, ISC) to detect tempo,
  beat timestamps, onset strength, and structural sections, and places every interior scene
  cut on a detected beat within <= 1 frame (`abs(cut_frame - round(beat_s * fps)) <= 1`,
  `abs(cut_s - beat_s) <= 1 / fps`).
- Lyric sync: transcribes song vocals with local ASR (`faster-whisper` via `WhisperAligner`)
  into per-word timestamps (`CaptionWord`), grouped into animated karaoke/lyric caption cues
  and exported to `lyrics.json`, `captions.srt`, and `captions.vtt`.
- Canonical rendering: produces a canonical `Timeline` and renders through `video_studio.render.render`
  + `verify_output`, writing a machine-checkable `beat_sync` report into `verify.json`.
- Process safety: every subprocess uses `video_studio.proc.run_bounded`.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import math
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from video_studio import caption_styles
from video_studio import media_library as ml
from video_studio.align import Word
from video_studio.audio import wav_duration_ms
from video_studio.captions import Cue, to_srt, to_vtt
from video_studio.config import Settings
from video_studio.effects import load_library
from video_studio.objectstore import ObjectStore, from_settings
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import RenderError, _ffmpeg, render, verify_output
from video_studio.timeline import (
    VERTICAL_CANVAS,
    XFADE_TRANSITIONS,
    Asset,
    AudioClip,
    Caption,
    CaptionFont,
    CaptionPreset,
    CaptionWord,
    CutFx,
    Motion,
    Provenance,
    Timeline,
    VisualClip,
)
from video_studio.tools.beats import DEFAULT_HOP_LENGTH, DEFAULT_MAX_ONSET_POINTS, DEFAULT_SR, analyze_audio

log = logging.getLogger(__name__)

MUSIC_VIDEO_JOB_KIND: Final[str] = "music_video"
AudioSourceKind = Literal["media_library", "licensed_track"]

DEFAULT_FPS: Final[int] = 30
MIN_FPS: Final[int] = 12
MAX_FPS: Final[int] = 60
DEFAULT_WIDTH: Final[int] = VERTICAL_CANVAS[0]
DEFAULT_HEIGHT: Final[int] = VERTICAL_CANVAS[1]
DEFAULT_CAPTION_STYLE: Final[str] = "sweep"
DEFAULT_TRANSITION: Final[str] = "none"
DEFAULT_CUT_EVERY_N_BEATS: Final[int] = 1
MIN_CUT_GAP_S: Final[float] = 0.15
DECODE_TIMEOUT_S: Final[int] = 120
LYRIC_WORDS_PER_CUE: Final[int] = 4
LYRIC_PAUSE_BREAK_MS: Final[int] = 700
LYRIC_MAX_CUE_MS: Final[int] = 3500
MAX_SCENE_MEDIA_IDS: Final[int] = 40

ALLOWED_TRANSITIONS: Final[tuple[str, ...]] = ("none", *XFADE_TRANSITIONS)
MOTION_CYCLE: Final[tuple[Motion, ...]] = ("zoom_in", "zoom_out", "push_in", "pull_out", "pan_left", "pan_right")

# Distinct high-contrast palette for deterministic procedural scenes when no scene_media_ids are supplied.
_SCENE_PALETTES: Final[tuple[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]], ...]] = (
    ((18, 28, 72), (56, 130, 246), (255, 225, 77)),  # Midnight cobalt & gold
    ((68, 16, 52), (225, 58, 128), (94, 242, 224)),  # Crimson magenta & cyan
    ((12, 58, 48), (24, 184, 136), (255, 196, 61)),  # Deep emerald & amber
    ((54, 26, 84), (146, 84, 245), (255, 118, 92)),  # Ultraviolet & coral
    ((64, 34, 14), (242, 132, 34), (245, 245, 255)),  # Burnt copper & ice
    ((14, 48, 74), (36, 188, 232), (255, 238, 102)),  # Deep ocean & sun
)

TranscribeFn = Callable[[Path], list[Word]]
ProgressFn = Callable[[float, str], None]
StageFn = Callable[[str], None]
CancelFn = Callable[[], bool]


class MusicVideoError(Exception):
    """Domain error for music video planning, validation, or isolation checks."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class MusicVideoNotFoundError(MusicVideoError):
    status_code: int = 404


class MusicVideoValidationError(MusicVideoError):
    status_code: int = 422


class MusicVideoUnavailableError(MusicVideoError):
    status_code: int = 503


class BeatSectionOut(BaseModel):
    index: int
    start_s: float
    end_s: float
    duration_s: float
    mean_energy: float


class BeatAnalysisOut(BaseModel):
    engine: str = "librosa"
    license: str = "ISC"
    librosa_version: str | None = None
    duration_s: float = 0.0
    sample_rate: int = DEFAULT_SR
    tempo_bpm: float = 0.0
    beat_count: int = 0
    beat_times: list[float] = Field(default_factory=list)
    onset_strength_mean: float = 0.0
    onset_strength_max: float = 0.0
    sections: list[BeatSectionOut] = Field(default_factory=list)


class BeatCutOut(BaseModel):
    index: int
    start_frame: int
    end_frame: int
    start_ms: int
    end_ms: int
    duration_ms: int
    beat_time_s: float | None = None
    beat_delta_frames: float | None = None
    beat_delta_ms: float | None = None
    scene_media_id: str | None = None
    motion: str = "zoom_in"
    transition: str = "none"


class LyricWordOut(BaseModel):
    text: str
    start_ms: int
    end_ms: int


class LyricCueOut(BaseModel):
    index: int
    text: str
    start_ms: int
    end_ms: int
    duration_ms: int
    words: list[LyricWordOut] = Field(default_factory=list)


class LyricsDataOut(BaseModel):
    synced: bool = False
    timing_source: str = "asr"
    language: str | None = None
    word_count: int = 0
    cue_count: int = 0
    words: list[LyricWordOut] = Field(default_factory=list)
    cues: list[LyricCueOut] = Field(default_factory=list)


class BeatAlignmentReport(BaseModel):
    fps: int
    frame_duration_ms: float
    beat_count: int
    cut_count: int
    interior_cut_count: int
    max_error_frames: float
    max_error_ms: float
    within_one_frame: bool


@dataclass(frozen=True)
class ResolvedAudio:
    source_kind: AudioSourceKind
    path: Path
    duration_ms: int | None
    provenance: dict[str, Any]
    media_id: uuid.UUID | None = None
    licensed_track_id: str | None = None


def _object_store(settings: Settings) -> ObjectStore | None:
    if settings.storage_backend == "s3":
        return from_settings(settings)
    return None


def librosa_available() -> tuple[bool, str | None]:
    """Return `(available, version)` for librosa (ISC)."""
    if importlib.util.find_spec("librosa") is None:
        return False, None
    try:
        version = importlib.metadata.version("librosa")
    except importlib.metadata.PackageNotFoundError:
        version = None
    return True, version


def asr_available() -> bool:
    """Return True when faster-whisper (`asr` extra) is installed."""
    return importlib.util.find_spec("faster_whisper") is not None


def list_licensed_tracks(settings: Settings) -> list[dict[str, Any]]:
    """Return commercially licensed music tracks from the configured effects library, if present."""
    lib = load_library(settings.effects_dir)
    if lib is None:
        return []
    out: list[dict[str, Any]] = []
    for asset in lib.manifest.assets:
        if asset.kind != "music":
            continue
        if lib.usable(asset.id, "music") is None:
            continue
        out.append(
            {
                "id": asset.id,
                "path": asset.path,
                "duration_ms": asset.duration_ms,
                "license": asset.license,
                "source": asset.source,
            }
        )
    return out


def capabilities(settings: Settings) -> dict[str, Any]:
    """Capability report for `GET /v1/music-videos/capabilities`."""
    has_librosa, librosa_ver = librosa_available()
    has_asr = asr_available()
    licensed_tracks = list_licensed_tracks(settings)
    return {
        "beat_detection": {
            "engine": "librosa",
            "license": "ISC",
            "available": has_librosa,
            "version": librosa_ver,
            "max_cut_error_frames": 1,
        },
        "lyric_asr": {
            "engine": "faster-whisper",
            "available": has_asr,
            "model": settings.upload_whisper_model,
        },
        "audio_sources": ["media_library", "licensed_track"],
        "licensed_tracks": licensed_tracks,
        "caption_styles": sorted(caption_styles.STYLES.keys()),
        "default_caption_style": DEFAULT_CAPTION_STYLE,
        "transitions": list(ALLOWED_TRANSITIONS),
        "default_fps": DEFAULT_FPS,
        "min_fps": MIN_FPS,
        "max_fps": MAX_FPS,
        "default_canvas": {"width": DEFAULT_WIDTH, "height": DEFAULT_HEIGHT},
        "cut_every_n_beats": {"min": 1, "max": 32, "default": DEFAULT_CUT_EVERY_N_BEATS},
    }


def validate_options(
    *,
    fps: int = DEFAULT_FPS,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    cut_every_n_beats: int = DEFAULT_CUT_EVERY_N_BEATS,
    start_beat: int = 0,
    transition: str = DEFAULT_TRANSITION,
    caption_style: str = DEFAULT_CAPTION_STYLE,
    caption_emoji: bool | None = None,
    visuals: str = "stock",
    lyrics_language: str | None = None,
    max_duration_s: float | None = None,
) -> dict[str, Any]:
    """Validate and normalize music-video configuration options."""
    if not (MIN_FPS <= fps <= MAX_FPS):
        raise MusicVideoValidationError(f"fps must be between {MIN_FPS} and {MAX_FPS}")
    if width < 240 or width > 4096 or width % 2 != 0:
        raise MusicVideoValidationError("width must be an even integer between 240 and 4096")
    if height < 240 or height > 4096 or height % 2 != 0:
        raise MusicVideoValidationError("height must be an even integer between 240 and 4096")
    if not (1 <= cut_every_n_beats <= 32):
        raise MusicVideoValidationError("cut_every_n_beats must be between 1 and 32")
    if not (0 <= start_beat <= 1000):
        raise MusicVideoValidationError("start_beat must be between 0 and 1000")
    if transition not in ALLOWED_TRANSITIONS:
        raise MusicVideoValidationError(
            f"unknown transition {transition!r}; choose 'none' or one of {', '.join(XFADE_TRANSITIONS)}"
        )
    if not caption_styles.is_known_style(caption_style):
        raise MusicVideoValidationError(
            f"unknown caption_style {caption_style!r}; choose one of {', '.join(sorted(caption_styles.STYLES))}"
        )
    if visuals not in ("stock", "ai", "procedural"):
        raise MusicVideoValidationError("visuals must be one of 'stock', 'ai', 'procedural'")
    clean_lang: str | None = None
    if lyrics_language is not None:
        stripped = lyrics_language.strip().lower()
        if stripped:
            if not (2 <= len(stripped) <= 10) or not all(c.isalpha() or c == "-" for c in stripped):
                raise MusicVideoValidationError("lyrics_language must be a valid ISO language code (e.g. 'en')")
            clean_lang = stripped
    if max_duration_s is not None:
        if not math.isfinite(max_duration_s) or max_duration_s < 1.0 or max_duration_s > 600.0:
            raise MusicVideoValidationError("max_duration_s must be between 1.0 and 600.0 seconds")
    return {
        "fps": int(fps),
        "width": int(width),
        "height": int(height),
        "cut_every_n_beats": int(cut_every_n_beats),
        "start_beat": int(start_beat),
        "transition": transition,
        "caption_style": caption_style,
        "caption_emoji": caption_emoji,
        "visuals": visuals,
        "lyrics_language": clean_lang,
        "max_duration_s": round(float(max_duration_s), 3) if max_duration_s is not None else None,
    }


def resolve_audio_source(
    tenant_id: uuid.UUID,
    settings: Settings,
    *,
    audio_media_id: uuid.UUID | str | None = None,
    licensed_track_id: str | None = None,
) -> ResolvedAudio:
    """Resolve and verify rights for either a tenant media library music item or a licensed library track.

    Strictly enforces tenant isolation: another tenant's `audio_media_id` raises `MusicVideoNotFoundError` (404).
    """
    has_media = audio_media_id is not None and str(audio_media_id).strip() != ""
    has_licensed = licensed_track_id is not None and str(licensed_track_id).strip() != ""
    if has_media == has_licensed:
        raise MusicVideoValidationError(
            "provide exactly one of 'audio_media_id' (rights-attested tenant music) or 'licensed_track_id'"
        )

    if has_media:
        store = _object_store(settings)
        try:
            item = ml.get_media_item(settings.data_dir, tenant_id, audio_media_id)
        except ml.MediaLibraryNotFoundError as exc:
            raise MusicVideoNotFoundError("audio media item not found") from exc
        except ml.MediaLibraryError as exc:
            raise MusicVideoError(str(exc), status_code=exc.status_code) from exc
        if item.category != "music":
            raise MusicVideoValidationError(
                f"media item {item.media_id} has category {item.category!r}; music videos require category 'music'"
            )
        try:
            checked_att = item.attestation.validate()
        except ml.MediaRightsAttestationError as exc:
            raise MusicVideoValidationError(str(exc)) from exc
        try:
            local_path = ml._ensure_verified_local_source(settings.data_dir, item, object_store=store)
        except ml.MediaLibraryNotFoundError as exc:
            raise MusicVideoNotFoundError("audio media item bytes not found") from exc
        prov = checked_att.to_provenance(item.media_id).model_dump(mode="json")
        prov["rights_attestation"] = checked_att.to_dict()
        prov["filename"] = item.filename
        prov["sha256"] = item.sha256
        return ResolvedAudio(
            source_kind="media_library",
            path=local_path,
            duration_ms=item.duration_ms,
            provenance=prov,
            media_id=item.media_id,
            licensed_track_id=None,
        )

    assert licensed_track_id is not None
    track_id = licensed_track_id.strip()
    lib = load_library(settings.effects_dir)
    if lib is None:
        raise MusicVideoNotFoundError(f"licensed track {track_id!r} not found (no effects library configured)")
    asset = lib.usable(track_id, "music")
    if asset is None:
        raise MusicVideoNotFoundError(f"licensed track {track_id!r} not found")
    assert settings.effects_dir is not None
    track_path = (settings.effects_dir / asset.path).resolve()
    try:
        track_path.relative_to(settings.effects_dir.resolve())
    except ValueError as exc:
        raise MusicVideoNotFoundError(f"licensed track {track_id!r} not found") from exc
    if not track_path.is_file():
        raise MusicVideoNotFoundError(f"licensed track {track_id!r} file is missing")
    prov = {
        "source": asset.source or "licensed-effects-library",
        "license": asset.license or "cleared-commercial-license",
        "track_id": asset.id,
        "sha256": asset.sha256,
    }
    return ResolvedAudio(
        source_kind="licensed_track",
        path=track_path,
        duration_ms=asset.duration_ms,
        provenance=prov,
        media_id=None,
        licensed_track_id=asset.id,
    )


def resolve_scene_media_items(
    tenant_id: uuid.UUID,
    settings: Settings,
    scene_media_ids: Sequence[uuid.UUID | str] | None,
) -> list[ml.MediaItem]:
    """Validate and fetch tenant-owned visual media items (`image`, `clip`, `logo`). 404 on cross-tenant/missing."""
    if not scene_media_ids:
        return []
    if len(scene_media_ids) > MAX_SCENE_MEDIA_IDS:
        raise MusicVideoValidationError(f"at most {MAX_SCENE_MEDIA_IDS} scene_media_ids are allowed")
    items: list[ml.MediaItem] = []
    for raw_id in scene_media_ids:
        try:
            item = ml.get_media_item(settings.data_dir, tenant_id, raw_id)
        except ml.MediaLibraryNotFoundError as exc:
            raise MusicVideoNotFoundError("scene media item not found") from exc
        except ml.MediaLibraryError as exc:
            raise MusicVideoError(str(exc), status_code=exc.status_code) from exc
        if item.category not in ("image", "clip", "logo"):
            raise MusicVideoValidationError(
                f"scene media item {item.media_id} has category {item.category!r}; expected image, clip, or logo"
            )
        items.append(item)
    return items


def analyze_song_beats(
    audio_path: Path,
    *,
    sr: int = DEFAULT_SR,
    hop_length: int = DEFAULT_HOP_LENGTH,
    max_onset_points: int = DEFAULT_MAX_ONSET_POINTS,
    max_duration_s: float | None = None,
) -> dict[str, Any]:
    """Analyze beats, tempo, onset strength, and sections with librosa (ISC)."""
    has_librosa, librosa_ver = librosa_available()
    if not has_librosa:
        raise MusicVideoUnavailableError("librosa is not installed; install with: uv sync --extra beats")
    try:
        raw = analyze_audio(
            audio_path,
            sr=sr,
            hop_length=hop_length,
            max_onset_points=max_onset_points,
        )
    except FileNotFoundError as exc:
        raise MusicVideoNotFoundError(str(exc)) from exc
    except RuntimeError as exc:
        raise MusicVideoError(str(exc), status_code=422) from exc

    duration_s = float(raw["duration_s"])
    beat_times = [float(t) for t in raw["beat_times"]]
    sections = list(raw.get("sections") or [])
    if max_duration_s is not None and duration_s > max_duration_s:
        duration_s = round(float(max_duration_s), 4)
        beat_times = [t for t in beat_times if t <= duration_s]
        trimmed_sections = []
        for sec in sections:
            start_s = float(sec["start_s"])
            if start_s >= duration_s:
                continue
            end_s = min(float(sec["end_s"]), duration_s)
            trimmed_sections.append(
                {
                    **sec,
                    "end_s": round(end_s, 4),
                    "duration_s": round(max(0.0, end_s - start_s), 4),
                }
            )
        sections = trimmed_sections

    onset = raw.get("onset_strength") or {}
    return {
        "engine": "librosa",
        "license": "ISC",
        "librosa_version": librosa_ver,
        "duration_s": round(duration_s, 4),
        "sample_rate": int(raw["sample_rate"]),
        "tempo_bpm": round(float(raw["tempo_bpm"]), 2),
        "beat_count": len(beat_times),
        "beat_times": [round(t, 4) for t in beat_times],
        "onset_strength_mean": round(float(onset.get("mean", 0.0)), 4),
        "onset_strength_max": round(float(onset.get("max", 0.0)), 4),
        "sections": sections,
    }


def plan_beat_cuts(
    beat_times: Sequence[float],
    duration_s: float,
    *,
    fps: int = DEFAULT_FPS,
    cut_every_n_beats: int = DEFAULT_CUT_EVERY_N_BEATS,
    start_beat: int = 0,
    scene_media_ids: Sequence[str] | None = None,
    transition: str = DEFAULT_TRANSITION,
    min_cut_gap_s: float = MIN_CUT_GAP_S,
) -> list[dict[str, Any]]:
    """Build contiguous scene cuts anchored to detected beats within <= 1 frame.

    Every interior boundary frame `f_i = round(beat_t * fps)` maps to `start_ms = round(f_i * 1000 / fps)`,
    guaranteeing `abs(round(start_ms * fps / 1000) - round(beat_t * fps)) == 0 <= 1` and
    `abs(start_ms / 1000 - beat_t) < 1 / fps`.
    """
    if duration_s <= 0.0:
        raise MusicVideoValidationError("audio duration must be positive")
    total_frames = max(2, round(duration_s * fps))
    min_frames = max(2, round(min_cut_gap_s * fps))

    selected_beats = [float(t) for t in beat_times[start_beat::cut_every_n_beats] if 0.0 < float(t) < duration_s]

    # Store tuples of (frame_index, anchor_beat_s | None)
    boundaries: list[tuple[int, float | None]] = [(0, None)]
    for t in selected_beats:
        frame = round(t * fps)
        if frame - boundaries[-1][0] >= min_frames and total_frames - frame >= min_frames:
            boundaries.append((frame, t))
    boundaries.append((total_frames, None))

    media_pool = [str(m) for m in (scene_media_ids or ())]
    cuts: list[dict[str, Any]] = []
    for idx in range(len(boundaries) - 1):
        start_f, beat_s = boundaries[idx]
        end_f, _ = boundaries[idx + 1]
        start_ms = round(start_f * 1000 / fps)
        end_ms = round(end_f * 1000 / fps)
        if end_ms <= start_ms:
            end_ms = start_ms + max(1, round(1000 / fps))
        beat_delta_frames: float | None = None
        beat_delta_ms: float | None = None
        if beat_s is not None:
            actual_frame = round(start_ms * fps / 1000)
            beat_delta_frames = round(abs(actual_frame - beat_s * fps), 4)
            beat_delta_ms = round(abs(start_ms - beat_s * 1000.0), 3)
        scene_media_id = media_pool[idx % len(media_pool)] if media_pool else None
        cuts.append(
            {
                "index": idx,
                "start_frame": start_f,
                "end_frame": end_f,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "duration_ms": end_ms - start_ms,
                "beat_time_s": round(beat_s, 4) if beat_s is not None else None,
                "beat_delta_frames": beat_delta_frames,
                "beat_delta_ms": beat_delta_ms,
                "scene_media_id": scene_media_id,
                "motion": MOTION_CYCLE[idx % len(MOTION_CYCLE)],
                "transition": transition if idx > 0 else "none",
            }
        )
    return cuts


def verify_beat_alignment(
    beat_cuts: Sequence[dict[str, Any]],
    beat_times: Sequence[float],
    *,
    fps: int = DEFAULT_FPS,
) -> dict[str, Any]:
    """Verify every interior scene cut lands on a detected beat within <= 1 frame."""
    frame_duration_ms = 1000.0 / fps
    interior = [c for c in beat_cuts[1:]]
    if not interior:
        return {
            "fps": fps,
            "frame_duration_ms": round(frame_duration_ms, 3),
            "beat_count": len(beat_times),
            "cut_count": len(beat_cuts),
            "interior_cut_count": 0,
            "max_error_frames": 0.0,
            "max_error_ms": 0.0,
            "within_one_frame": True,
        }
    if not beat_times:
        return {
            "fps": fps,
            "frame_duration_ms": round(frame_duration_ms, 3),
            "beat_count": 0,
            "cut_count": len(beat_cuts),
            "interior_cut_count": len(interior),
            "max_error_frames": float("inf"),
            "max_error_ms": float("inf"),
            "within_one_frame": False,
        }
    max_err_frames = 0.0
    max_err_ms = 0.0
    for cut in interior:
        cut_s = float(cut["start_ms"]) / 1000.0
        nearest = min(beat_times, key=lambda b: abs(b - cut_s))
        err_ms = abs(cut_s - nearest) * 1000.0
        err_frames = err_ms / frame_duration_ms
        max_err_ms = max(max_err_ms, err_ms)
        max_err_frames = max(max_err_frames, err_frames)
    return {
        "fps": fps,
        "frame_duration_ms": round(frame_duration_ms, 3),
        "beat_count": len(beat_times),
        "cut_count": len(beat_cuts),
        "interior_cut_count": len(interior),
        "max_error_frames": round(max_err_frames, 4),
        "max_error_ms": round(max_err_ms, 3),
        "within_one_frame": max_err_frames <= 1.0 + 1e-6,
    }


def _decode_audio_to_wav(
    src: Path,
    dst_wav: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    max_duration_s: float | None = None,
    timeout_s: int = DECODE_TIMEOUT_S,
) -> Path:
    """Decode local audio to PCM WAV using `run_bounded`."""
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
    ]
    if max_duration_s is not None:
        cmd += ["-t", f"{max_duration_s:.3f}"]
    cmd += [
        "-i",
        str(src),
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        str(channels),
        "-ar",
        str(sample_rate),
        "-c:a",
        "pcm_s16le",
        str(dst_wav),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"audio decode timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError("audio decode failed: ffmpeg output exceeded limit") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip()[-500:]
        raise RenderError(f"audio decode failed: {tail}")
    return dst_wav


_ASR_ALIGNERS: dict[str, Any] = {}


def _default_asr_transcribe(
    settings: Settings,
    duration_ms: int,
    *,
    language: str | None = None,
) -> TranscribeFn:
    if not asr_available():
        raise MusicVideoUnavailableError(
            "lyric transcription requires faster-whisper (install with: uv sync --extra asr)"
        )
    from video_studio.align import WhisperAligner

    model = settings.upload_whisper_model

    def run(wav: Path) -> list[Word]:
        aligner = _ASR_ALIGNERS.setdefault(model, WhisperAligner(model_size=model))
        effective_lang = language or ("en" if model.endswith(".en") else None)
        deadline = time.monotonic() + 60.0 + 2.5 * (duration_ms / 1000.0)
        try:
            return aligner.words(wav, language=effective_lang, deadline=deadline)
        except TimeoutError as exc:
            raise RenderError("ASR lyric transcription timed out") from exc

    return run


def group_lyric_words(
    words: Sequence[Word],
    *,
    duration_ms: int,
    words_per_cue: int = LYRIC_WORDS_PER_CUE,
    max_gap_ms: int = LYRIC_PAUSE_BREAK_MS,
    max_cue_ms: int = LYRIC_MAX_CUE_MS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Clamp ASR words to `[0, duration_ms]` and group them into rhythmic lyric caption cues."""
    clean_words: list[dict[str, Any]] = []
    cursor = 0
    for w in words:
        text = " ".join(str(w.text).split()).strip()
        if not text:
            continue
        start_ms = max(cursor, min(int(w.start_ms), max(0, duration_ms - 1)))
        end_ms = max(start_ms + 1, min(int(w.end_ms), duration_ms))
        if start_ms >= duration_ms:
            break
        clean_words.append({"text": text[:100], "start_ms": start_ms, "end_ms": end_ms})
        cursor = start_ms

    if not clean_words:
        return [], []

    cues: list[dict[str, Any]] = []
    bucket: list[dict[str, Any]] = []

    def _flush() -> None:
        if not bucket:
            return
        text = " ".join(item["text"] for item in bucket)[:200]
        start_ms = bucket[0]["start_ms"]
        end_ms = max(start_ms + 1, bucket[-1]["end_ms"])
        cues.append(
            {
                "index": len(cues),
                "text": text,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "duration_ms": end_ms - start_ms,
                "words": list(bucket),
            }
        )
        bucket.clear()

    for idx, item in enumerate(clean_words):
        if bucket:
            gap = item["start_ms"] - bucket[-1]["end_ms"]
            span = item["end_ms"] - bucket[0]["start_ms"]
            if len(bucket) >= words_per_cue or gap >= max_gap_ms or span >= max_cue_ms:
                _flush()
        bucket.append(item)
        if item["text"].endswith((".", "!", "?", "…")) or idx == len(clean_words) - 1:
            _flush()
    _flush()
    return clean_words, cues


def transcribe_song_lyrics(
    audio_path: Path,
    settings: Settings,
    *,
    duration_ms: int,
    language: str | None = None,
    transcribe_fn: TranscribeFn | None = None,
) -> dict[str, Any]:
    """Run ASR on song audio and return structured word-timed lyric cues."""
    with tempfile.TemporaryDirectory(prefix="vs-mv-asr-") as tmp:
        wav_path = Path(tmp) / "song_asr.wav"
        _decode_audio_to_wav(
            audio_path,
            wav_path,
            sample_rate=16000,
            channels=1,
            max_duration_s=duration_ms / 1000.0,
        )
        fn = transcribe_fn or _default_asr_transcribe(settings, duration_ms, language=language)
        raw_words = fn(wav_path)
    words, cues = group_lyric_words(raw_words, duration_ms=duration_ms)
    return {
        "synced": True,
        "timing_source": "asr",
        "language": language,
        "word_count": len(words),
        "cue_count": len(cues),
        "words": words,
        "cues": cues,
    }


def lyrics_to_cues(lyrics: dict[str, Any]) -> list[Cue]:
    """Convert stored lyrics dict into canonical `video_studio.captions.Cue` objects."""
    out: list[Cue] = []
    for c in lyrics.get("cues") or []:
        word_tuples = tuple((str(w["text"]), int(w["start_ms"]), int(w["end_ms"])) for w in (c.get("words") or []))
        out.append(
            Cue(
                text=str(c["text"]),
                start_ms=int(c["start_ms"]),
                duration_ms=max(1, int(c["duration_ms"])),
                words=word_tuples or None,
            )
        )
    return out


def lyrics_to_srt(lyrics: dict[str, Any]) -> str:
    return to_srt(lyrics_to_cues(lyrics))


def lyrics_to_vtt(lyrics: dict[str, Any]) -> str:
    return to_vtt(lyrics_to_cues(lyrics))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _generate_procedural_scene(
    out_path: Path,
    *,
    width: int,
    height: int,
    scene_index: int,
    tempo_bpm: float,
) -> Path:
    """Create a distinct high-contrast geometric PNG card for each beat-aligned scene (zero external calls)."""
    bg, mid, accent = _SCENE_PALETTES[scene_index % len(_SCENE_PALETTES)]
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    # Diagonal color band + bold geometric rhythm bars distinct per scene index.
    band_y = int(height * (0.18 + 0.09 * (scene_index % 4)))
    draw.rectangle((0, band_y, width, band_y + height // 4), fill=mid)

    bar_count = 6 + (scene_index % 4)
    margin = width // 10
    span = width - 2 * margin
    bar_w = max(12, span // (bar_count * 2))
    for i in range(bar_count):
        x0 = margin + i * (span // bar_count)
        phase = ((i + scene_index * 2) % 5 + 1) / 5.0
        bar_h = int(height * 0.22 * phase)
        y1 = int(height * 0.52)
        y0 = y1 - bar_h
        draw.rounded_rectangle((x0, y0, x0 + bar_w, y1), radius=bar_w // 3, fill=accent)

    # Accent circle positioned differently per scene so frame diffs across beat cuts are unmistakable.
    cx = int(width * (0.22 + 0.16 * (scene_index % 4)))
    cy = int(height * 0.28)
    r = min(width, height) // 9
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=accent)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def render_music_video(
    *,
    title: str,
    tenant_id: uuid.UUID,
    job_dir: Path,
    settings: Settings,
    audio: ResolvedAudio,
    options: dict[str, Any],
    beat_analysis: dict[str, Any] | None = None,
    lyrics: dict[str, Any] | None = None,
    resync_lyrics: bool = False,
    caption_font: CaptionFont | None = None,
    caption_font_file: Path | None = None,
    max_duration_ms: int | None = None,
    transcribe_fn: TranscribeFn | None = None,
    on_stage: StageFn = lambda _s: None,
    on_progress: ProgressFn = lambda _f, _d: None,
    is_cancelled: CancelFn = lambda: False,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Execute the full beat-synced + ASR lyric-captioned music video render pipeline.

    Returns `(summary, beat_analysis, beat_cuts, lyrics)`.
    """
    from video_studio.pipeline import Cancelled

    def _check_cancel() -> None:
        if is_cancelled():
            raise Cancelled("job cancelled")

    fps = int(options.get("fps", DEFAULT_FPS))
    width = int(options.get("width", DEFAULT_WIDTH))
    height = int(options.get("height", DEFAULT_HEIGHT))
    cut_every_n_beats = int(options.get("cut_every_n_beats", DEFAULT_CUT_EVERY_N_BEATS))
    start_beat = int(options.get("start_beat", 0))
    transition = str(options.get("transition", DEFAULT_TRANSITION))
    caption_style = str(options.get("caption_style", DEFAULT_CAPTION_STYLE))
    caption_emoji = options.get("caption_emoji")
    lyrics_language = options.get("lyrics_language")
    scene_media_ids: list[str] = list(options.get("scene_media_ids") or [])
    opt_max_s = options.get("max_duration_s")

    cap_s: float | None = float(opt_max_s) if opt_max_s is not None else None
    if max_duration_ms is not None:
        plan_cap_s = max_duration_ms / 1000.0
        cap_s = min(cap_s, plan_cap_s) if cap_s is not None else plan_cap_s

    job_dir.mkdir(parents=True, exist_ok=True)
    _check_cancel()

    # 1. Stage song audio (44.1 kHz stereo PCM WAV) into job_dir/audio/song.wav
    on_stage("audio")
    on_progress(0.05, "decoding song audio")
    song_wav = job_dir / "audio" / "song.wav"
    _decode_audio_to_wav(audio.path, song_wav, sample_rate=44100, channels=2, max_duration_s=cap_s)
    song_duration_ms = wav_duration_ms(song_wav)
    if song_duration_ms <= 0:
        raise RenderError("decoded song audio has zero duration")
    song_duration_s = song_duration_ms / 1000.0
    _check_cancel()

    # 2. Librosa (ISC) beat analysis + frame-exact beat cuts
    on_stage("beats")
    on_progress(0.15, "analyzing beats with librosa")
    if (
        beat_analysis
        and beat_analysis.get("beat_times") is not None
        and abs(float(beat_analysis.get("duration_s", 0.0)) - song_duration_s) <= 0.25
    ):
        analysis = dict(beat_analysis)
        analysis["duration_s"] = round(song_duration_s, 4)
        analysis["beat_times"] = [t for t in analysis["beat_times"] if 0.0 <= float(t) <= song_duration_s]
        analysis["beat_count"] = len(analysis["beat_times"])
    else:
        analysis = analyze_song_beats(song_wav, max_duration_s=song_duration_s)

    beat_cuts = plan_beat_cuts(
        analysis["beat_times"],
        song_duration_s,
        fps=fps,
        cut_every_n_beats=cut_every_n_beats,
        start_beat=start_beat,
        scene_media_ids=scene_media_ids,
        transition=transition,
    )
    alignment = verify_beat_alignment(beat_cuts, analysis["beat_times"], fps=fps)
    if not alignment["within_one_frame"]:
        raise RenderError(f"beat cut alignment exceeded one frame ({alignment['max_error_frames']} frames)")
    _write_json_atomic(
        job_dir / "beats.json",
        {
            "analysis": analysis,
            "cuts": beat_cuts,
            "alignment": alignment,
        },
    )
    _check_cancel()

    # 3. ASR lyric timing
    on_stage("lyrics")
    on_progress(0.30, "timing lyric captions with ASR")
    total_ms = beat_cuts[-1]["end_ms"]
    if lyrics and lyrics.get("synced") and not resync_lyrics:
        lyric_data = dict(lyrics)
    else:
        lyric_data = transcribe_song_lyrics(
            song_wav,
            settings,
            duration_ms=total_ms,
            language=lyrics_language,
            transcribe_fn=transcribe_fn,
        )
    _write_json_atomic(job_dir / "lyrics.json", lyric_data)
    (job_dir / "captions.srt").write_text(lyrics_to_srt(lyric_data), encoding="utf-8")
    (job_dir / "captions.vtt").write_text(lyrics_to_vtt(lyric_data), encoding="utf-8")
    _check_cancel()

    # 4. Stage visuals for each beat-cut segment
    on_stage("visuals")
    on_progress(0.42, "staging beat-synced visuals")
    assets: list[Asset] = []
    audio_prov = Provenance(
        source=str(audio.provenance.get("source") or audio.source_kind),
        license=str(audio.provenance.get("license") or "cleared-commercial-license"),
        author=audio.provenance.get("author"),
        upload_id=str(audio.media_id) if audio.media_id else None,
    )
    assets.append(
        Asset(
            id="song",
            kind="audio",
            path="audio/song.wav",
            sha256=_sha256_file(song_wav),
            provenance=audio_prov,
        )
    )

    staged_media_by_id: dict[str, str] = {}
    if scene_media_ids:
        store = _object_store(settings)
        media_items = resolve_scene_media_items(tenant_id, settings, scene_media_ids)
        media_dir = job_dir / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        for idx, item in enumerate(media_items):
            key = str(item.media_id)
            if key in staged_media_by_id:
                continue
            src_path = ml._ensure_verified_local_source(settings.data_dir, item, object_store=store)
            rel = f"media/lib_{idx:03d}{item.canonical_ext}"
            dst = job_dir / rel
            shutil.copyfile(src_path, dst)
            asset_id = f"lib_{idx:03d}"
            assets.append(
                Asset(
                    id=asset_id,
                    kind=item.timeline_asset_kind(),
                    path=rel,
                    sha256=_sha256_file(dst),
                    provenance=item.to_provenance(),
                )
            )
            staged_media_by_id[key] = asset_id

    visual_clips: list[VisualClip] = []
    cut_fxs: list[CutFx] = []
    for cut in beat_cuts:
        idx = int(cut["index"])
        media_key = cut.get("scene_media_id")
        if media_key and media_key in staged_media_by_id:
            asset_id = staged_media_by_id[media_key]
        else:
            rel = f"media/beat_{idx:03d}.png"
            dst = job_dir / rel
            _generate_procedural_scene(
                dst,
                width=width,
                height=height,
                scene_index=idx,
                tempo_bpm=float(analysis.get("tempo_bpm") or 0.0),
            )
            asset_id = f"beat_{idx:03d}"
            assets.append(
                Asset(
                    id=asset_id,
                    kind="image",
                    path=rel,
                    sha256=_sha256_file(dst),
                    provenance=Provenance(source="procedural-music-video", license="generated"),
                )
            )
        visual_clips.append(
            VisualClip(
                asset_id=asset_id,
                start_ms=int(cut["start_ms"]),
                duration_ms=int(cut["duration_ms"]),
                motion=cut["motion"],
            )
        )
        if idx > 0 and transition != "none" and int(cut["duration_ms"]) >= 100:
            cut_fxs.append(
                CutFx(
                    at_ms=int(cut["start_ms"]), name=transition, duration_ms=max(100, min(300, int(cut["duration_ms"])))
                )
            )

    # 5. Build canonical Timeline with ASR word-timed captions
    on_stage("timeline")
    on_progress(0.50, "building beat-synced timeline")
    caption_items: list[Caption] = []
    for cue in lyric_data.get("cues") or []:
        c_start = int(cue["start_ms"])
        c_dur = int(cue["duration_ms"])
        if c_start >= total_ms:
            continue
        c_dur = max(1, min(c_dur, total_ms - c_start))
        c_words = [
            CaptionWord(
                text=str(w["text"]),
                start_ms=max(c_start, min(int(w["start_ms"]), c_start + c_dur - 1)),
                end_ms=max(
                    max(c_start, min(int(w["start_ms"]), c_start + c_dur - 1)) + 1,
                    min(int(w["end_ms"]), c_start + c_dur),
                ),
            )
            for w in (cue.get("words") or [])
        ]
        caption_items.append(
            Caption(
                text=str(cue["text"]),
                start_ms=c_start,
                duration_ms=c_dur,
                words=c_words or None,
            )
        )

    staged_font: CaptionFont | None = None
    if caption_font is not None and caption_font_file is not None and caption_font_file.is_file():
        fonts_dir = job_dir / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        rel_font = f"fonts/{caption_font_file.name}"
        shutil.copyfile(caption_font_file, job_dir / rel_font)
        staged_font = caption_font.model_copy(update={"path": rel_font})

    audio_clip = AudioClip(
        asset_id="song",
        start_ms=0,
        duration_ms=min(song_duration_ms, total_ms),
        gain_db=0.0,
    )
    tl = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=total_ms,
        assets=assets,
        items=[*visual_clips, audio_clip, *caption_items],
        cuts=cut_fxs,
        caption_preset=CaptionPreset(style=caption_style, emoji=caption_emoji),
        caption_font=staged_font,
    )
    (job_dir / "timeline.json").write_text(tl.model_dump_json(indent=2), encoding="utf-8")
    _check_cancel()

    # 6. Render MP4 via canonical renderer & verify with ffprobe
    on_stage("render")
    out_mp4 = job_dir / "output.mp4"
    render(
        tl,
        job_dir,
        job_dir / "work",
        out_mp4,
        timeout_s=settings.render_timeout_s,
        progress=lambda f, d: on_progress(0.52 + 0.45 * f, d),
        effects_root=settings.effects_dir,
    )
    summary = verify_output(out_mp4, tl)
    summary["kind"] = MUSIC_VIDEO_JOB_KIND
    summary["title"] = title
    summary["beat_sync"] = {
        "engine": "librosa",
        "license": "ISC",
        "tempo_bpm": analysis["tempo_bpm"],
        "beat_count": analysis["beat_count"],
        **alignment,
    }
    summary["lyrics"] = {
        "synced": bool(lyric_data.get("synced")),
        "timing_source": lyric_data.get("timing_source", "asr"),
        "language": lyric_data.get("language"),
        "word_count": int(lyric_data.get("word_count", 0)),
        "cue_count": int(lyric_data.get("cue_count", 0)),
    }
    summary["audio_provenance"] = audio.provenance
    _write_json_atomic(job_dir / "verify.json", summary)
    on_progress(1.0, "done")
    return summary, analysis, beat_cuts, lyric_data
