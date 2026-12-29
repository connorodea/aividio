from __future__ import annotations

import array
import hashlib
import hmac
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import uuid
import wave
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_RTL_LANGUAGES = frozenset({"ar", "dv", "fa", "he", "iw", "ps", "ur", "yi"})
_RTL_SCRIPTS = frozenset({"Arab", "Hebr", "Syrc", "Thaa"})

# Curated ISO 639-1 / common dubbing primary subtags -> (Display Name, expansion_vs_en, chars_per_sec, syl_per_sec)
_LANGUAGE_PROFILES: dict[str, tuple[str, float, float, float]] = {
    "ar": ("Arabic", 1.12, 13.5, 4.8),
    "bg": ("Bulgarian", 1.16, 14.0, 5.0),
    "bn": ("Bengali", 1.14, 13.5, 4.9),
    "cs": ("Czech", 1.15, 14.0, 5.0),
    "da": ("Danish", 1.10, 14.5, 5.0),
    "de": ("German", 1.22, 14.2, 5.1),
    "el": ("Greek", 1.18, 14.5, 5.3),
    "en": ("English", 1.00, 15.0, 4.6),
    "es": ("Spanish", 1.20, 15.5, 5.8),
    "fa": ("Persian", 1.14, 13.5, 4.8),
    "fi": ("Finnish", 1.16, 13.8, 5.1),
    "fil": ("Filipino", 1.18, 14.8, 5.4),
    "fr": ("French", 1.18, 15.0, 5.3),
    "he": ("Hebrew", 1.05, 13.2, 4.7),
    "hi": ("Hindi", 1.15, 14.0, 5.2),
    "hu": ("Hungarian", 1.16, 14.0, 5.0),
    "id": ("Indonesian", 1.15, 14.8, 5.3),
    "it": ("Italian", 1.16, 15.2, 5.6),
    "ja": ("Japanese", 1.08, 7.8, 6.5),
    "ko": ("Korean", 1.04, 8.5, 5.6),
    "ms": ("Malay", 1.14, 14.5, 5.2),
    "nl": ("Dutch", 1.14, 14.6, 5.0),
    "no": ("Norwegian", 1.08, 14.5, 4.9),
    "pl": ("Polish", 1.17, 14.0, 5.0),
    "pt": ("Portuguese", 1.18, 15.0, 5.5),
    "ro": ("Romanian", 1.16, 14.8, 5.3),
    "ru": ("Russian", 1.15, 13.8, 5.0),
    "sv": ("Swedish", 1.08, 14.5, 4.9),
    "ta": ("Tamil", 1.20, 13.5, 5.4),
    "te": ("Telugu", 1.18, 13.5, 5.3),
    "th": ("Thai", 1.10, 12.5, 4.8),
    "tr": ("Turkish", 1.14, 14.4, 5.2),
    "uk": ("Ukrainian", 1.15, 13.8, 5.0),
    "ur": ("Urdu", 1.15, 13.5, 4.9),
    "vi": ("Vietnamese", 1.08, 14.5, 4.9),
    "zh": ("Chinese", 0.92, 5.8, 5.2),
}

_REGION_LABELS: dict[str, str] = {
    "419": "Latin America",
    "AR": "Argentina",
    "AU": "Australia",
    "BR": "Brazil",
    "CA": "Canada",
    "CN": "China",
    "CO": "Colombia",
    "DE": "Germany",
    "EG": "Egypt",
    "ES": "Spain",
    "FR": "France",
    "GB": "United Kingdom",
    "HK": "Hong Kong",
    "IL": "Israel",
    "IN": "India",
    "IR": "Iran",
    "IT": "Italy",
    "JP": "Japan",
    "KR": "South Korea",
    "MX": "Mexico",
    "PK": "Pakistan",
    "PL": "Poland",
    "PT": "Portugal",
    "SA": "Saudi Arabia",
    "TW": "Taiwan",
    "UA": "Ukraine",
    "US": "United States",
}

_LATIN_VOWELS_RE = re.compile(r"[aeiouyáéíóúàèìòùâêîôûäëïöüãõ]+", re.IGNORECASE)


class DubbingSyncValidationError(ValueError):
    """Raised when BCP-47 tags, dubbing budgets, tempo ratios, symlinks, or HMAC checks fail."""

    status_code: int = 422

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class DubbingSyncNotFoundError(LookupError):
    """Raised when a dubbing sync manifest does not exist or belongs to another tenant."""

    status_code: int = 404

    def __init__(self, detail: str, *, status_code: int = 404) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class LocaleProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bcp47_tag: str
    language: str
    script: str | None = None
    region: str | None = None
    is_rtl: bool = False
    display_name: str
    expansion_factor: float
    target_chars_per_sec: float
    target_syllables_per_sec: float


class DubSourceCue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue_id: str
    start_s: float
    end_s: float
    source_text: str
    translated_text: str | None = None


class CueDubBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue_id: str
    start_s: float
    end_s: float
    window_duration_s: float
    max_target_chars: int
    max_target_syllables: int
    rtl_wrapped_preview: str | None = None
    estimated_unadjusted_duration_s: float
    projected_tempo_ratio: float
    exceeds_max_tempo: bool
    needs_script_condensation: bool
    recommended_char_trim: int = 0


class DubBudgetPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    locale: LocaleProfile
    max_tempo_ratio: float
    cues: list[CueDubBudget]
    condensation_required_count: int


class WavProbeInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    sample_rate_hz: int
    channels: int
    sample_width_bytes: int
    num_frames: int
    duration_s: float


class SegmentTempoPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue_id: str
    raw_duration_s: float
    target_start_s: float
    target_end_s: float
    target_window_s: float
    raw_tempo_ratio: float
    applied_tempo_ratio: float
    atempo_stages: list[str] = Field(default_factory=list)
    post_tempo_pad_s: float = 0.0
    needs_text_condensation: bool = False


class DubAudioSegmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue_id: str
    start_s: float
    end_s: float
    wav_path: Path | str
    translated_text: str = ""


class AlignedDubSegmentReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue_id: str
    target_start_s: float
    target_end_s: float
    actual_start_s: float
    actual_voiced_end_s: float
    actual_window_end_s: float
    start_drift_ms: float
    window_end_drift_ms: float
    raw_duration_s: float
    applied_tempo_ratio: float
    atempo_stages: list[str] = Field(default_factory=list)
    used_ffmpeg: bool
    translated_text: str = ""


class SyncedDubTrackResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bcp47_locale: str
    display_name: str
    is_rtl: bool
    output_wav_path: str
    audio_sha256: str
    sample_rate_hz: int
    channels: int
    duration_s: float
    target_total_duration_s: float
    max_drift_ms: float
    segments: list[AlignedDubSegmentReport]


class LocalizedTrackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    synced_track: SyncedDubTrackResult
    localized_title: str
    localized_description: str = ""


class LocalizedDubTrackEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bcp47_locale: str
    display_name: str
    is_rtl: bool
    localized_title: str
    localized_description: str
    audio_wav_path: str
    audio_sha256: str
    duration_s: float
    max_drift_ms: float
    vtt_path: str
    vtt_sha256: str
    srt_path: str
    srt_sha256: str
    cue_count: int


class MultiLangDubManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    tenant_id: str
    project_id: str
    source_locale: str
    tracks: list[LocalizedDubTrackEntry]
    created_at: str
    signature_hex: str


def _ensure_finite_positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DubbingSyncValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval <= 0.0:
        raise DubbingSyncValidationError(f"{name} must be > 0.")
    return fval


def _ensure_finite_non_negative(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DubbingSyncValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval < 0.0:
        raise DubbingSyncValidationError(f"{name} must be >= 0.")
    return fval


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    if not candidate.is_symlink():
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path) -> None:
    if path.is_symlink():
        raise DubbingSyncValidationError(f"Symlink path rejected: {path}")
    for ancestor in path.parents:
        if _is_macos_private_root_symlink(ancestor):
            continue
        if ancestor.is_symlink():
            raise DubbingSyncValidationError(f"Symlink ancestor directory rejected: {ancestor}")


def _read_bytes_nofollow(path: Path | str, *, max_bytes: int = 256 * 1024 * 1024) -> bytes:
    target = Path(path)
    _reject_symlink_chain(target)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise DubbingSyncValidationError(f"Unsafe or unreadable file '{target}': {exc}") from exc
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise DubbingSyncValidationError(f"File '{target}' exceeds {max_bytes}-byte safety cap.")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _write_bytes_nofollow(path: Path | str, data: bytes) -> Path:
    target = Path(path)
    _reject_symlink_chain(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_chain(target.parent)

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o644)
    except OSError as exc:
        raise DubbingSyncValidationError(f"Unsafe or unwriteable path '{target}': {exc}") from exc
    try:
        offset = 0
        while offset < len(data):
            written = os.write(fd, data[offset:])
            if written <= 0:
                raise DubbingSyncValidationError(f"Short write to '{target}'.")
            offset += written
    finally:
        os.close(fd)
    return target


def parse_bcp47_locale(tag: str) -> LocaleProfile:
    """Validate and canonicalize a BCP-47 locale tag (`language[-Script][-Region]`)."""
    cleaned = tag.strip()
    if not cleaned or "_" in cleaned or "--" in cleaned or cleaned.startswith("-") or cleaned.endswith("-"):
        raise DubbingSyncValidationError(f"Invalid BCP-47 locale tag: '{tag}'.")

    subtags = cleaned.split("-")
    if len(subtags) > 3:
        raise DubbingSyncValidationError(f"Unsupported BCP-47 subtag depth in '{tag}'.")

    lang = subtags[0].lower()
    if not (2 <= len(lang) <= 3 and lang.isalpha()) or lang not in _LANGUAGE_PROFILES:
        raise DubbingSyncValidationError(f"Unsupported or invalid BCP-47 primary language subtag '{subtags[0]}'.")

    script: str | None = None
    region: str | None = None
    idx = 1
    if idx < len(subtags) and len(subtags[idx]) == 4 and subtags[idx].isalpha():
        script = subtags[idx].title()
        idx += 1
    if idx < len(subtags):
        reg_cand = subtags[idx]
        if len(reg_cand) == 2 and reg_cand.isalpha():
            region = reg_cand.upper()
        elif len(reg_cand) == 3 and reg_cand.isdigit():
            region = reg_cand
        else:
            raise DubbingSyncValidationError(f"Invalid BCP-47 region/script subtag '{reg_cand}' in '{tag}'.")
        idx += 1
    if idx != len(subtags):
        raise DubbingSyncValidationError(f"Unexpected trailing subtags in BCP-47 locale '{tag}'.")

    canonical_parts = [lang]
    if script is not None:
        canonical_parts.append(script)
    if region is not None:
        canonical_parts.append(region)
    canonical = "-".join(canonical_parts)

    base_name, expansion, cps, sps = _LANGUAGE_PROFILES[lang]
    if region is not None:
        reg_label = _REGION_LABELS.get(region, region)
        display_name = f"{base_name} ({reg_label})"
    elif script is not None:
        display_name = f"{base_name} ({script})"
    else:
        display_name = base_name

    is_rtl = (lang in _RTL_LANGUAGES) or (script in _RTL_SCRIPTS if script else False)
    return LocaleProfile(
        bcp47_tag=canonical,
        language=lang,
        script=script,
        region=region,
        is_rtl=is_rtl,
        display_name=display_name,
        expansion_factor=expansion,
        target_chars_per_sec=cps,
        target_syllables_per_sec=sps,
    )


def wrap_rtl_bidi_cue_text(text: str, *, is_rtl: bool) -> str:
    """Wrap RTL cue lines with Unicode RLE (`U+202B`), PDF (`U+202C`), and trailing RLM (`U+200F`)."""
    cleaned_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not cleaned_lines:
        return ""
    if not is_rtl:
        return "\n".join(cleaned_lines)
    wrapped: list[str] = []
    for line in cleaned_lines:
        stripped_marks = line.strip("\u202a\u202b\u202c\u200e\u200f")
        wrapped.append(f"\u202b{stripped_marks}\u202c\u200f")
    return "\n".join(wrapped)


def _estimate_spoken_units(text: str, language: str) -> tuple[int, int]:
    """Return `(visible_char_count, estimated_syllable_or_mora_count)` for spoken-duration budgeting."""
    visible = "".join(ch for ch in text.strip() if not ch.isspace() and unicodedata.category(ch) not in ("Cf", "Mn"))
    if not visible:
        return 0, 0

    if language in ("ja", "zh", "ko"):
        cjk_units = sum(1 for ch in visible if ch.isalnum())
        return len(visible), max(1, cjk_units)

    words = [w for w in re.split(r"\s+", text.strip()) if w]
    syllables = 0
    for w in words:
        vowel_clusters = len(_LATIN_VOWELS_RE.findall(w))
        if vowel_clusters > 0:
            syllables += vowel_clusters
        else:
            alpha_cnt = sum(1 for ch in w if ch.isalnum())
            syllables += max(1, round(alpha_cnt / 2.6)) if alpha_cnt else 0
    return len(text.strip()), max(1, syllables)


def plan_isochronous_dub_budget(
    cues: Sequence[DubSourceCue | Mapping[str, Any]],
    *,
    target_locale: str,
    max_tempo_ratio: float = 1.25,
) -> DubBudgetPlan:
    """Compute per-cue character/syllable dubbing budgets and flag translations exceeding `max_tempo_ratio`."""
    locale = parse_bcp47_locale(target_locale)
    max_tempo = _ensure_finite_positive(max_tempo_ratio, "max_tempo_ratio")
    if max_tempo < 1.0 or max_tempo > 2.5:
        raise DubbingSyncValidationError("max_tempo_ratio must be between 1.0 and 2.5.")
    if not cues:
        raise DubbingSyncValidationError("cues must contain at least one cue.")

    parsed_cues: list[DubSourceCue] = [
        c if isinstance(c, DubSourceCue) else DubSourceCue.model_validate(dict(c)) for c in cues
    ]

    cue_budgets: list[CueDubBudget] = []
    condensation_count = 0
    prev_end = 0.0

    for idx, cue in enumerate(parsed_cues):
        start_s = _ensure_finite_non_negative(cue.start_s, "start_s")
        end_s = _ensure_finite_positive(cue.end_s, "end_s")
        if end_s <= start_s:
            raise DubbingSyncValidationError(f"Cue '{cue.cue_id}' has end_s ({end_s}) <= start_s ({start_s}).")
        if idx > 0 and start_s < prev_end - 1e-9:
            raise DubbingSyncValidationError(f"Cue '{cue.cue_id}' overlaps previous cue end ({prev_end}s).")
        prev_end = end_s

        src_clean = cue.source_text.strip()
        if not src_clean:
            raise DubbingSyncValidationError(f"Cue '{cue.cue_id}' has empty source_text.")

        win_dur = end_s - start_s
        max_chars = max(1, math.floor(win_dur * locale.target_chars_per_sec * max_tempo))
        max_syllables = max(1, math.floor(win_dur * locale.target_syllables_per_sec * max_tempo))

        if cue.translated_text is not None and cue.translated_text.strip():
            cand_text = cue.translated_text.strip()
            char_cnt, syl_cnt = _estimate_spoken_units(cand_text, locale.language)
            est_by_chars = char_cnt / locale.target_chars_per_sec
            est_by_syl = syl_cnt / locale.target_syllables_per_sec
            est_dur = max(est_by_chars, est_by_syl)
            rtl_preview = wrap_rtl_bidi_cue_text(cand_text, is_rtl=locale.is_rtl)
        else:
            src_chars, src_syl = _estimate_spoken_units(src_clean, "en")
            char_cnt = round(src_chars * locale.expansion_factor)
            est_dur = max(
                (src_chars / 15.0) * locale.expansion_factor,
                (src_syl / 4.6) * locale.expansion_factor,
            )
            rtl_preview = None

        proj_tempo = round(est_dur / win_dur, 4)
        exceeds = proj_tempo > max_tempo + 1e-6
        trim_chars = max(1, char_cnt - max_chars) if exceeds else 0
        if exceeds:
            condensation_count += 1

        cue_budgets.append(
            CueDubBudget(
                cue_id=cue.cue_id,
                start_s=round(start_s, 6),
                end_s=round(end_s, 6),
                window_duration_s=round(win_dur, 6),
                max_target_chars=max_chars,
                max_target_syllables=max_syllables,
                rtl_wrapped_preview=rtl_preview,
                estimated_unadjusted_duration_s=round(est_dur, 4),
                projected_tempo_ratio=proj_tempo,
                exceeds_max_tempo=exceeds,
                needs_script_condensation=exceeds,
                recommended_char_trim=trim_chars,
            )
        )

    return DubBudgetPlan(
        locale=locale,
        max_tempo_ratio=max_tempo,
        cues=cue_budgets,
        condensation_required_count=condensation_count,
    )


def build_atempo_filter_chain(tempo_ratio: float) -> list[str]:
    """Decompose an arbitrary positive tempo ratio into valid `[0.5, 2.0]` FFmpeg `atempo` stages."""
    ratio = _ensure_finite_positive(tempo_ratio, "tempo_ratio")
    if ratio < 0.05 or ratio > 16.0:
        raise DubbingSyncValidationError(f"tempo_ratio ({ratio}) outside supported [0.05, 16.0] range.")
    if abs(ratio - 1.0) <= 1e-4:
        return []

    stages: list[str] = []
    remaining = ratio
    while remaining > 2.0 + 1e-9:
        stages.append("atempo=2.000000")
        remaining /= 2.0
    while remaining < 0.5 - 1e-9:
        stages.append("atempo=0.500000")
        remaining /= 0.5
    if abs(remaining - 1.0) > 1e-4 or not stages:
        stages.append(f"atempo={remaining:.6f}")
    return stages


def probe_wav_duration_safe(wav_path: Path | str) -> WavProbeInfo:
    """Safely inspect a PCM WAV file without following symlinks."""
    raw_bytes = _read_bytes_nofollow(wav_path)
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
    except (wave.Error, EOFError) as exc:
        raise DubbingSyncValidationError(f"Invalid WAV container '{wav_path}': {exc}") from exc

    if channels < 1 or framerate < 8_000 or sampwidth not in (1, 2, 3, 4) or nframes <= 0:
        raise DubbingSyncValidationError(
            f"Unsupported or empty WAV parameters in '{wav_path}' "
            f"(channels={channels}, rate={framerate}, width={sampwidth}, frames={nframes})."
        )
    return WavProbeInfo(
        path=str(Path(wav_path)),
        sample_rate_hz=framerate,
        channels=channels,
        sample_width_bytes=sampwidth,
        num_frames=nframes,
        duration_s=nframes / float(framerate),
    )


def compute_segment_tempo_plan(
    *,
    cue_id: str,
    wav_path: Path | str | None = None,
    raw_duration_s: float | None = None,
    target_start_s: float,
    target_end_s: float,
    min_tempo: float = 0.85,
    max_tempo: float = 1.25,
    allow_extreme_chained_atempo: bool = False,
) -> SegmentTempoPlan:
    """Plan pitch-preserving tempo adjustment and trailing silence pad for a single scene cue."""
    t_start = _ensure_finite_non_negative(target_start_s, "target_start_s")
    t_end = _ensure_finite_positive(target_end_s, "target_end_s")
    if t_end <= t_start:
        raise DubbingSyncValidationError(f"Cue '{cue_id}' target_end_s ({t_end}) <= target_start_s ({t_start}).")

    min_t = _ensure_finite_positive(min_tempo, "min_tempo")
    max_t = _ensure_finite_positive(max_tempo, "max_tempo")
    if min_t > 1.0 or max_t < 1.0 or min_t >= max_t:
        raise DubbingSyncValidationError("Expected 0 < min_tempo <= 1.0 <= max_tempo with min_tempo < max_tempo.")

    if wav_path is not None:
        measured = probe_wav_duration_safe(wav_path).duration_s
    elif raw_duration_s is not None:
        measured = _ensure_finite_positive(raw_duration_s, "raw_duration_s")
    else:
        raise DubbingSyncValidationError("Either wav_path or raw_duration_s must be provided.")

    window_s = t_end - t_start
    raw_ratio = measured / window_s

    if raw_ratio > max_t + 1e-6 and not allow_extreme_chained_atempo:
        raise DubbingSyncValidationError(
            f"Cue '{cue_id}' needs_text_condensation: raw_tempo_ratio={raw_ratio:.3f}x "
            f"exceeds max_tempo={max_t:.2f}x (raw={measured:.3f}s, window={window_s:.3f}s)."
        )

    if allow_extreme_chained_atempo and (raw_ratio > max_t or raw_ratio < min_t):
        applied = raw_ratio
    elif raw_ratio < min_t:
        applied = min_t
    else:
        applied = raw_ratio

    stretched_dur = measured / applied
    pad_s = max(0.0, window_s - stretched_dur)
    stages = build_atempo_filter_chain(applied)

    return SegmentTempoPlan(
        cue_id=cue_id,
        raw_duration_s=round(measured, 6),
        target_start_s=round(t_start, 6),
        target_end_s=round(t_end, 6),
        target_window_s=round(window_s, 6),
        raw_tempo_ratio=round(raw_ratio, 6),
        applied_tempo_ratio=round(applied, 6),
        atempo_stages=stages,
        post_tempo_pad_s=round(pad_s, 6),
        needs_text_condensation=False,
    )


def _decode_wav_to_mono_or_stereo_int16(raw_wav_bytes: bytes, target_channels: int) -> tuple[array.array[int], int]:
    with wave.open(io.BytesIO(raw_wav_bytes), "rb") as wf:
        in_ch = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        in_sr = wf.getframerate()
        nframes = wf.getnframes()
        pcm_bytes = wf.readframes(nframes)

    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(pcm_bytes)
        if sys.byteorder != "little":
            samples.byteswap()
    elif sampwidth == 1:
        samples = array.array("h", ((b - 128) << 8 for b in pcm_bytes))
    elif sampwidth == 4:
        raw32 = array.array("i")
        raw32.frombytes(pcm_bytes)
        if sys.byteorder != "little":
            raw32.byteswap()
        samples = array.array("h", (val >> 16 for val in raw32))
    else:
        # 24-bit signed little-endian PCM
        samples = array.array("h")
        for offset in range(0, len(pcm_bytes) - 2, 3):
            val = int.from_bytes(pcm_bytes[offset : offset + 3], "little", signed=True)
            samples.append(val >> 8)

    total_frames = len(samples) // in_ch
    if in_ch == target_channels:
        return samples[: total_frames * target_channels], in_sr

    converted = array.array("h")
    if target_channels == 1:
        for f_idx in range(total_frames):
            acc = 0
            base = f_idx * in_ch
            for c_idx in range(in_ch):
                acc += samples[base + c_idx]
            converted.append(int(acc // in_ch))
    else:
        for f_idx in range(total_frames):
            mono_val = samples[f_idx * in_ch]
            for _ in range(target_channels):
                converted.append(mono_val)
    return converted, in_sr


def _apply_declick_envelope(samples: array.array[int], channels: int, sample_rate_hz: int) -> None:
    total_frames = len(samples) // channels
    fade_frames = min(max(1, round(0.005 * sample_rate_hz)), total_frames // 4)
    if fade_frames <= 1:
        return
    for i in range(fade_frames):
        gain = 0.5 * (1.0 - math.cos(math.pi * i / float(fade_frames)))
        end_i = total_frames - 1 - i
        for ch in range(channels):
            samples[i * channels + ch] = int(round(samples[i * channels + ch] * gain))
            samples[end_i * channels + ch] = int(round(samples[end_i * channels + ch] * gain))


def _stretch_pcm16_stdlib(
    raw_wav_bytes: bytes,
    *,
    applied_tempo_ratio: float,
    target_sample_rate_hz: int,
    target_channels: int,
) -> array.array[int]:
    in_samples, in_sr = _decode_wav_to_mono_or_stereo_int16(raw_wav_bytes, target_channels)
    in_frames = len(in_samples) // target_channels
    if in_frames == 0:
        return array.array("h")

    in_dur_s = in_frames / float(in_sr)
    out_dur_s = in_dur_s / applied_tempo_ratio
    out_frames = max(1, round(out_dur_s * target_sample_rate_hz))
    step = (in_frames - 1) / float(max(1, out_frames - 1)) if out_frames > 1 else 0.0

    out = array.array("h", [0] * (out_frames * target_channels))
    for out_idx in range(out_frames):
        src_pos = out_idx * step
        idx0 = min(in_frames - 1, int(src_pos))
        idx1 = min(in_frames - 1, idx0 + 1)
        frac = src_pos - idx0
        base0 = idx0 * target_channels
        base1 = idx1 * target_channels
        out_base = out_idx * target_channels
        for ch in range(target_channels):
            s0 = in_samples[base0 + ch]
            s1 = in_samples[base1 + ch]
            interp = round(s0 + (s1 - s0) * frac)
            out[out_base + ch] = max(-32768, min(32767, interp))

    _apply_declick_envelope(out, target_channels, target_sample_rate_hz)
    return out


def _stretch_pcm16_ffmpeg(
    raw_wav_bytes: bytes,
    *,
    ffmpeg_bin: str,
    atempo_stages: Sequence[str],
    target_sample_rate_hz: int,
    target_channels: int,
) -> array.array[int] | None:
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        in_file = td_path / "seg_in.wav"
        out_file = td_path / "seg_out.wav"
        in_file.write_bytes(raw_wav_bytes)

        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(in_file),
        ]
        if atempo_stages:
            cmd.extend(["-af", ",".join(atempo_stages)])
        cmd.extend(
            [
                "-ac",
                str(target_channels),
                "-ar",
                str(target_sample_rate_hz),
                "-c:a",
                "pcm_s16le",
                str(out_file),
            ]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0 or not out_file.is_file():
            return None
        stretched_bytes = out_file.read_bytes()
    samples, _ = _decode_wav_to_mono_or_stereo_int16(stretched_bytes, target_channels)
    _apply_declick_envelope(samples, target_channels, target_sample_rate_hz)
    return samples


def assemble_synced_dub_track(
    *,
    segments: Sequence[DubAudioSegmentInput | Mapping[str, Any]],
    output_wav_path: Path | str,
    total_duration_s: float,
    bcp47_locale: str = "es-419",
    sample_rate_hz: int = 24000,
    channels: int = 1,
    min_tempo: float = 0.85,
    max_tempo: float = 1.25,
    allow_extreme_chained_atempo: bool = False,
    max_allowed_drift_s: float = 0.040,
    prefer_ffmpeg: bool = True,
) -> SyncedDubTrackResult:
    """Assemble a sample-accurate 16-bit PCM WAV dubbing track with `<= 40ms` scene-cut drift."""
    locale = parse_bcp47_locale(bcp47_locale)
    total_dur = _ensure_finite_positive(total_duration_s, "total_duration_s")
    drift_cap_s = _ensure_finite_positive(max_allowed_drift_s, "max_allowed_drift_s")
    if sample_rate_hz not in (16000, 22050, 24000, 32000, 44100, 48000):
        raise DubbingSyncValidationError(f"Unsupported sample_rate_hz ({sample_rate_hz}).")
    if channels not in (1, 2):
        raise DubbingSyncValidationError("channels must be 1 (mono) or 2 (stereo).")
    if not segments:
        raise DubbingSyncValidationError("segments must contain at least one dubbing audio segment.")

    out_target = Path(output_wav_path)
    _reject_symlink_chain(out_target)

    parsed_segs = [
        s if isinstance(s, DubAudioSegmentInput) else DubAudioSegmentInput.model_validate(dict(s)) for s in segments
    ]

    ffmpeg_bin = shutil.which("ffmpeg") if prefer_ffmpeg else None
    master_pcm = array.array("h")
    written_frames = 0
    prev_end_s = 0.0
    max_drift_ms = 0.0
    reports: list[AlignedDubSegmentReport] = []

    for idx, seg in enumerate(parsed_segs):
        s_start = _ensure_finite_non_negative(seg.start_s, "start_s")
        s_end = _ensure_finite_positive(seg.end_s, "end_s")
        if s_end <= s_start:
            raise DubbingSyncValidationError(f"Segment '{seg.cue_id}' has end_s <= start_s.")
        if s_end > total_dur + 1e-6:
            raise DubbingSyncValidationError(
                f"Segment '{seg.cue_id}' end_s ({s_end}) exceeds total_duration_s ({total_dur})."
            )
        if idx > 0 and s_start < prev_end_s - 1e-9:
            raise DubbingSyncValidationError(f"Segment '{seg.cue_id}' overlaps previous segment end.")
        prev_end_s = s_end

        plan = compute_segment_tempo_plan(
            cue_id=seg.cue_id,
            wav_path=seg.wav_path,
            target_start_s=s_start,
            target_end_s=s_end,
            min_tempo=min_tempo,
            max_tempo=max_tempo,
            allow_extreme_chained_atempo=allow_extreme_chained_atempo,
        )
        raw_wav_bytes = _read_bytes_nofollow(seg.wav_path)

        stretched: array.array[int] | None = None
        used_ff = False
        if ffmpeg_bin is not None:
            stretched = _stretch_pcm16_ffmpeg(
                raw_wav_bytes,
                ffmpeg_bin=ffmpeg_bin,
                atempo_stages=plan.atempo_stages,
                target_sample_rate_hz=sample_rate_hz,
                target_channels=channels,
            )
            if stretched is not None:
                used_ff = True

        if stretched is None:
            stretched = _stretch_pcm16_stdlib(
                raw_wav_bytes,
                applied_tempo_ratio=plan.applied_tempo_ratio,
                target_sample_rate_hz=sample_rate_hz,
                target_channels=channels,
            )

        target_start_frame = max(written_frames, round(s_start * sample_rate_hz))
        target_end_frame = max(target_start_frame + 1, round(s_end * sample_rate_hz))
        window_frames = target_end_frame - target_start_frame

        lead_silence_frames = target_start_frame - written_frames
        if lead_silence_frames > 0:
            master_pcm.extend([0] * (lead_silence_frames * channels))
            written_frames += lead_silence_frames

        actual_start_s = written_frames / float(sample_rate_hz)
        stretched_frames = len(stretched) // channels

        if stretched_frames > window_frames:
            clipped = array.array("h", stretched[: window_frames * channels])
            _apply_declick_envelope(clipped, channels, sample_rate_hz)
            master_pcm.extend(clipped)
            voiced_frames = window_frames
        else:
            master_pcm.extend(stretched)
            voiced_frames = stretched_frames
            tail_pad_frames = window_frames - stretched_frames
            if tail_pad_frames > 0:
                master_pcm.extend([0] * (tail_pad_frames * channels))

        actual_voiced_end_s = (written_frames + voiced_frames) / float(sample_rate_hz)
        written_frames += window_frames
        actual_window_end_s = written_frames / float(sample_rate_hz)

        start_drift_ms = abs(actual_start_s - s_start) * 1000.0
        end_drift_ms = abs(actual_window_end_s - s_end) * 1000.0
        max_drift_ms = max(max_drift_ms, start_drift_ms, end_drift_ms)

        if start_drift_ms > drift_cap_s * 1000.0 + 1e-6 or end_drift_ms > drift_cap_s * 1000.0 + 1e-6:
            raise DubbingSyncValidationError(
                f"Scene boundary drift exceeded {drift_cap_s * 1000:.1f}ms on cue '{seg.cue_id}'."
            )

        reports.append(
            AlignedDubSegmentReport(
                cue_id=seg.cue_id,
                target_start_s=round(s_start, 6),
                target_end_s=round(s_end, 6),
                actual_start_s=round(actual_start_s, 6),
                actual_voiced_end_s=round(actual_voiced_end_s, 6),
                actual_window_end_s=round(actual_window_end_s, 6),
                start_drift_ms=round(start_drift_ms, 4),
                window_end_drift_ms=round(end_drift_ms, 4),
                raw_duration_s=plan.raw_duration_s,
                applied_tempo_ratio=plan.applied_tempo_ratio,
                atempo_stages=plan.atempo_stages,
                used_ffmpeg=used_ff,
                translated_text=seg.translated_text,
            )
        )

    total_target_frames = max(written_frames, round(total_dur * sample_rate_hz))
    final_pad_frames = total_target_frames - written_frames
    if final_pad_frames > 0:
        master_pcm.extend([0] * (final_pad_frames * channels))
        written_frames += final_pad_frames

    pcm_le = array.array("h", master_pcm)
    if sys.byteorder != "little":
        pcm_le.byteswap()

    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(pcm_le.tobytes())

    wav_payload = wav_buf.getvalue()
    _write_bytes_nofollow(out_target, wav_payload)
    audio_sha = hashlib.sha256(wav_payload).hexdigest()
    actual_total_dur = written_frames / float(sample_rate_hz)

    if abs(actual_total_dur - total_dur) > 0.020 + 1e-6:
        raise DubbingSyncValidationError(
            f"Master dub duration ({actual_total_dur:.4f}s) drifted > 20ms from target ({total_dur:.4f}s)."
        )

    return SyncedDubTrackResult(
        bcp47_locale=locale.bcp47_tag,
        display_name=locale.display_name,
        is_rtl=locale.is_rtl,
        output_wav_path=str(out_target),
        audio_sha256=audio_sha,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        duration_s=round(actual_total_dur, 6),
        target_total_duration_s=round(total_dur, 6),
        max_drift_ms=round(max_drift_ms, 4),
        segments=reports,
    )


def _format_vtt_ts(seconds: float) -> str:
    ms_total = max(0, round(seconds * 1000))
    hours = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    mins = rem // 60_000
    rem %= 60_000
    secs = rem // 1_000
    millis = rem % 1_000
    return f"{hours:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def _escape_vtt_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _render_localized_vtt_and_srt(track: SyncedDubTrackResult) -> tuple[str, str]:
    vtt_blocks = [f"WEBVTT\nKind: captions\nLanguage: {track.bcp47_locale}", ""]
    srt_blocks: list[str] = []

    cue_settings = " direction:rtl align:end" if track.is_rtl else ""
    for idx, seg in enumerate(track.segments, start=1):
        start_vtt = _format_vtt_ts(seg.actual_start_s)
        end_vtt = _format_vtt_ts(seg.actual_window_end_s)
        raw_caption = re.sub(r"[\r\n]+", " ", seg.translated_text or seg.cue_id).strip()

        vtt_wrapped = wrap_rtl_bidi_cue_text(_escape_vtt_text(raw_caption), is_rtl=track.is_rtl)
        vtt_blocks.append(f"{idx}\n{start_vtt} --> {end_vtt}{cue_settings}\n{vtt_wrapped}")
        vtt_blocks.append("")

        srt_safe = wrap_rtl_bidi_cue_text(raw_caption.replace("-->", "-- >"), is_rtl=track.is_rtl)
        srt_blocks.append(f"{idx}\n{start_vtt.replace('.', ',')} --> {end_vtt.replace('.', ',')}\n{srt_safe}")

    return "\n".join(vtt_blocks).rstrip() + "\n", "\n\n".join(srt_blocks) + "\n"


def _validate_youtube_localization(title: str, description: str) -> tuple[str, str]:
    clean_title = re.sub(r"[\x00-\x1f\x7f]+", " ", title).strip()
    if not clean_title or len(clean_title) > 100:
        raise DubbingSyncValidationError("localized_title must be 1..100 characters.")
    if "<" in clean_title or ">" in clean_title:
        raise DubbingSyncValidationError("localized_title cannot contain '<' or '>' angle brackets.")

    clean_desc = description.strip()
    if len(clean_desc) > 5000:
        raise DubbingSyncValidationError("localized_description cannot exceed 5000 characters.")
    if "<" in clean_desc or ">" in clean_desc:
        raise DubbingSyncValidationError("localized_description cannot contain '<' or '>' angle brackets.")
    return clean_title, clean_desc


def _canonical_manifest_payload(
    *,
    manifest_id: str,
    tenant_id: str,
    project_id: str,
    source_locale: str,
    tracks: Sequence[LocalizedDubTrackEntry],
    created_at: str,
) -> bytes:
    payload = {
        "manifest_id": manifest_id,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_locale": source_locale,
        "tracks": [t.model_dump(mode="json") for t in tracks],
        "created_at": created_at,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _coerce_secret_bytes(signing_secret: str | bytes) -> bytes:
    raw = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else bytes(signing_secret)
    if len(raw) < 16:
        raise DubbingSyncValidationError("signing_secret must be at least 16 bytes.")
    return raw


def build_multilang_track_manifest(
    *,
    tenant_id: str,
    project_id: str,
    source_locale: str = "en-US",
    tracks: Sequence[LocalizedTrackInput | Mapping[str, Any]],
    output_dir: Path | str,
    signing_secret: str | bytes,
    manifest_id: str | None = None,
) -> MultiLangDubManifest:
    """Package multi-language synced audio tracks + localized `.vtt`/`.srt` files into a signed manifest."""
    t_id = tenant_id.strip()
    p_id = project_id.strip()
    if not t_id or not p_id:
        raise DubbingSyncValidationError("tenant_id and project_id must be non-empty.")

    src_profile = parse_bcp47_locale(source_locale)
    secret_bytes = _coerce_secret_bytes(signing_secret)
    if not tracks:
        raise DubbingSyncValidationError("tracks must contain at least one localized track.")

    pack_dir = Path(output_dir)
    _reject_symlink_chain(pack_dir)
    pack_dir.mkdir(parents=True, exist_ok=True)
    _reject_symlink_chain(pack_dir)

    seen_locales: set[str] = set()
    entries: list[LocalizedDubTrackEntry] = []

    for raw_item in tracks:
        item = (
            raw_item
            if isinstance(raw_item, LocalizedTrackInput)
            else LocalizedTrackInput.model_validate(dict(raw_item))
        )
        loc_profile = parse_bcp47_locale(item.synced_track.bcp47_locale)
        if loc_profile.bcp47_tag in seen_locales:
            raise DubbingSyncValidationError(f"Duplicate locale '{loc_profile.bcp47_tag}' in manifest.")
        seen_locales.add(loc_profile.bcp47_tag)

        clean_title, clean_desc = _validate_youtube_localization(
            item.localized_title,
            item.localized_description,
        )

        # Verify WAV file integrity on disk matches synced_track.audio_sha256
        disk_wav_bytes = _read_bytes_nofollow(item.synced_track.output_wav_path)
        disk_sha = hashlib.sha256(disk_wav_bytes).hexdigest()
        if not hmac.compare_digest(disk_sha, item.synced_track.audio_sha256):
            raise DubbingSyncValidationError(f"Audio SHA-256 mismatch on disk for '{loc_profile.bcp47_tag}'.")

        vtt_text, srt_text = _render_localized_vtt_and_srt(item.synced_track)
        slug = loc_profile.bcp47_tag.replace("-", "_")
        vtt_path = _write_bytes_nofollow(pack_dir / f"captions_{slug}.vtt", vtt_text.encode("utf-8"))
        srt_path = _write_bytes_nofollow(pack_dir / f"captions_{slug}.srt", srt_text.encode("utf-8"))

        entries.append(
            LocalizedDubTrackEntry(
                bcp47_locale=loc_profile.bcp47_tag,
                display_name=loc_profile.display_name,
                is_rtl=loc_profile.is_rtl,
                localized_title=clean_title,
                localized_description=clean_desc,
                audio_wav_path=str(Path(item.synced_track.output_wav_path)),
                audio_sha256=disk_sha,
                duration_s=item.synced_track.duration_s,
                max_drift_ms=item.synced_track.max_drift_ms,
                vtt_path=str(vtt_path),
                vtt_sha256=hashlib.sha256(vtt_text.encode("utf-8")).hexdigest(),
                srt_path=str(srt_path),
                srt_sha256=hashlib.sha256(srt_text.encode("utf-8")).hexdigest(),
                cue_count=len(item.synced_track.segments),
            )
        )

    m_id = (manifest_id or f"dubm_{uuid.uuid4().hex}").strip()
    created_at = datetime.now(UTC).isoformat()
    canonical = _canonical_manifest_payload(
        manifest_id=m_id,
        tenant_id=t_id,
        project_id=p_id,
        source_locale=src_profile.bcp47_tag,
        tracks=entries,
        created_at=created_at,
    )
    sig_hex = hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()

    manifest = MultiLangDubManifest(
        manifest_id=m_id,
        tenant_id=t_id,
        project_id=p_id,
        source_locale=src_profile.bcp47_tag,
        tracks=entries,
        created_at=created_at,
        signature_hex=sig_hex,
    )
    _write_bytes_nofollow(
        pack_dir / "dub_manifest.json",
        (manifest.model_dump_json(indent=2) + "\n").encode("utf-8"),
    )
    return manifest


def verify_dub_manifest(manifest: MultiLangDubManifest, *, signing_secret: str | bytes) -> bool:
    """Verify HMAC-SHA256 authenticity of a `MultiLangDubManifest`, raising `422` on tamper."""
    secret_bytes = _coerce_secret_bytes(signing_secret)
    canonical = _canonical_manifest_payload(
        manifest_id=manifest.manifest_id,
        tenant_id=manifest.tenant_id,
        project_id=manifest.project_id,
        source_locale=manifest.source_locale,
        tracks=manifest.tracks,
        created_at=manifest.created_at,
    )
    expected = hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, manifest.signature_hex):
        raise DubbingSyncValidationError(f"HMAC-SHA256 verification failed for dub manifest '{manifest.manifest_id}'.")
    return True


class DubbingSyncStore:
    """SQLite WAL store for `MultiLangDubManifest` records with HMAC verification and tenant isolation."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        target = Path(db_path)
        _reject_symlink_chain(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_chain(target.parent)

        self._db_path = target
        self._signing_key = _coerce_secret_bytes(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"DubbingSyncStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        _reject_symlink_chain(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def inspect_pragmas(self) -> dict[str, int | str]:
        with self._connect() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        return {
            "journal_mode": journal_mode,
            "busy_timeout": busy_timeout,
            "foreign_keys": foreign_keys,
        }

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dubbing_sync_manifests (
                    manifest_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    source_locale TEXT NOT NULL,
                    tracks_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hex TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_dubbing_sync_tenant_created
                ON dubbing_sync_manifests (tenant_id, created_at DESC);
                """
            )
            conn.commit()

    def save_manifest(self, manifest: MultiLangDubManifest) -> MultiLangDubManifest:
        verify_dub_manifest(manifest, signing_secret=self._signing_key)
        tracks_json = json.dumps(
            [t.model_dump(mode="json") for t in manifest.tracks],
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT tenant_id FROM dubbing_sync_manifests WHERE manifest_id = ?",
                (manifest.manifest_id,),
            ).fetchone()
            if existing is not None and str(existing["tenant_id"]) != manifest.tenant_id:
                raise DubbingSyncNotFoundError(f"Manifest '{manifest.manifest_id}' not found.")
            conn.execute(
                """
                INSERT OR REPLACE INTO dubbing_sync_manifests (
                    manifest_id, tenant_id, project_id, source_locale,
                    tracks_json, created_at, signature_hex
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    manifest.manifest_id,
                    manifest.tenant_id,
                    manifest.project_id,
                    manifest.source_locale,
                    tracks_json,
                    manifest.created_at,
                    manifest.signature_hex,
                ),
            )
            conn.commit()
        return manifest

    def _row_to_manifest(self, row: sqlite3.Row) -> MultiLangDubManifest:
        try:
            tracks = [LocalizedDubTrackEntry.model_validate(item) for item in json.loads(str(row["tracks_json"]))]
        except Exception as exc:
            raise DubbingSyncValidationError(f"Corrupted tracks_json in stored manifest: {exc}") from exc

        manifest = MultiLangDubManifest(
            manifest_id=str(row["manifest_id"]),
            tenant_id=str(row["tenant_id"]),
            project_id=str(row["project_id"]),
            source_locale=str(row["source_locale"]),
            tracks=tracks,
            created_at=str(row["created_at"]),
            signature_hex=str(row["signature_hex"]),
        )
        verify_dub_manifest(manifest, signing_secret=self._signing_key)
        return manifest

    def get_manifest(self, tenant_id: str, manifest_id: str) -> MultiLangDubManifest:
        t_id = tenant_id.strip()
        m_id = manifest_id.strip()
        if not t_id or not m_id:
            raise DubbingSyncValidationError("tenant_id and manifest_id must be non-empty.")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT manifest_id, tenant_id, project_id, source_locale,
                       tracks_json, created_at, signature_hex
                FROM dubbing_sync_manifests
                WHERE manifest_id = ? AND tenant_id = ?
                """,
                (m_id, t_id),
            ).fetchone()
        if row is None:
            raise DubbingSyncNotFoundError(f"Dubbing manifest '{m_id}' not found.")
        return self._row_to_manifest(row)

    def list_manifests(self, tenant_id: str, *, limit: int = 50) -> list[MultiLangDubManifest]:
        t_id = tenant_id.strip()
        if not t_id:
            raise DubbingSyncValidationError("tenant_id must be non-empty.")
        if limit < 1 or limit > 500:
            raise DubbingSyncValidationError("limit must be between 1 and 500.")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT manifest_id, tenant_id, project_id, source_locale,
                       tracks_json, created_at, signature_hex
                FROM dubbing_sync_manifests
                WHERE tenant_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (t_id, limit),
            ).fetchall()
        return [self._row_to_manifest(r) for r in rows]
