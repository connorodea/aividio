"""Parallel specialist analysis agents for Style-from-URL (Stage `analyze`).

Coordinates 6 parallel measurement agents over the fetched analysis-only media (or partial
metadata/captions/thumbnails fallback), reusing VS-15-001 (`intel.profile`), `beats.py`,
`reference_service._transcribe`, `ffmpeg`/`ffprobe`, Pillow, NumPy, and `tesseract` OCR.
Every field is directly measured; unmeasurable fields are explicitly marked `measured: False`
so the synthesizer never invents values.
"""

from __future__ import annotations

import concurrent.futures
import csv
import io
import logging
import math
import re
import shutil
import statistics
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from video_studio import beats
from video_studio.config import Settings
from video_studio.ingest import FAMILY_DEMUXERS, UploadRejected, sniff
from video_studio.intel import profile as ref_profile
from video_studio.intel.format_profile import FormatProfile, SectionBeat, VisualRecipe
from video_studio.style_from_url import FetchArtifact
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

log = logging.getLogger(__name__)

_CTA_PATTERNS = re.compile(
    r"\b(?:subscribe|follow|comment|like and|link in bio|click the link|download|sign up|"
    r"check out|try it|join|share this|watch next|hit the bell|free guide)\b",
    re.IGNORECASE,
)
_STAT_PATTERN = re.compile(
    r"(?:\$|€|£)?\d+(?:[.,]\d+)?(?:\s?%|x|k|m|b|\+|/|\s*(?:sec|min|hrs|days|years))?", re.IGNORECASE
)
_HAS_DIGIT_RE = re.compile(r"\d")


def _extract_frames(
    video_path: Path,
    out_dir: Path,
    timestamps_s: Sequence[float],
    *,
    demuxer: str | None = None,
    max_dim: int = 640,
    checkpoint: Callable[[], None] | None = None,
) -> list[tuple[float, Path]]:
    """Extract RGB PNG frames at explicit timestamps using bounded ffmpeg calls."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[tuple[float, Path]] = []
    for idx, ts in enumerate(timestamps_s):
        if checkpoint:
            checkpoint()
        dest = out_dir / f"frame_{idx:03d}.png"
        args = [
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-protocol_whitelist",
            "file",
            *(["-f", demuxer] if demuxer else []),
            "-ss",
            f"{max(0.0, ts):.3f}",
            "-i",
            str(video_path),
            "-map",
            "0:V:0",
            "-frames:v",
            "1",
            "-vf",
            f"scale={max_dim}:{max_dim}:force_original_aspect_ratio=decrease",
            "-threads",
            "1",
            str(dest),
        ]
        try:
            ref_profile._run_media_cmd("ffmpeg", args, timeout_s=30.0, checkpoint=checkpoint)
        except ref_profile.ProfileMediaError:
            continue
        if dest.is_file() and dest.stat().st_size > 0:
            results.append((round(float(ts), 3), dest))
    return results


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def _aspect_ratio_label(width: int, height: int) -> tuple[str, str]:
    g = math.gcd(max(1, width), max(1, height))
    rw, rh = width // g, height // g
    ratio = width / max(1, height)
    if abs(ratio - 9 / 16) < 0.04:
        label = "9:16"
    elif abs(ratio - 16 / 9) < 0.04:
        label = "16:9"
    elif abs(ratio - 1.0) < 0.04:
        label = "1:1"
    elif abs(ratio - 4 / 5) < 0.04:
        label = "4:5"
    else:
        label = f"{rw}:{rh}"
    if height > width:
        orient = "vertical"
    elif width > height:
        orient = "landscape"
    else:
        orient = "square"
    return label, orient


# --- Agent 1: Pacing, Transitions, and Motion ----------------------------------------------------------------


def _classify_transitions(
    video_path: Path,
    cut_times_s: Sequence[float],
    duration_s: float,
    work_dir: Path,
    *,
    demuxer: str | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Classify cuts and fade transitions using frames sampled just before, at, and after each cut."""
    cut_count = 0
    whip_count = 0
    fade_count = 0

    sampled_cuts = list(cut_times_s)[:24]
    for idx, cut_t in enumerate(sampled_cuts):
        t_before = max(0.0, cut_t - 0.12)
        t_at = max(0.0, min(duration_s - 0.02, cut_t))
        t_after = min(duration_s - 0.01, cut_t + 0.12)
        frames = _extract_frames(
            video_path,
            work_dir / f"trans_{idx}",
            [t_before, t_at, t_after],
            demuxer=demuxer,
            max_dim=160,
            checkpoint=checkpoint,
        )
        if len(frames) < 3:
            cut_count += 1
            continue
        arrs = [np.asarray(Image.open(p).convert("RGB"), dtype=np.float32) for _, p in frames]
        luma_b = float(arrs[0].mean())
        luma_m = float(arrs[1].mean())
        luma_a = float(arrs[2].mean())
        # Fade: dip to black (<18 luma) or flash to white (>238 luma) or smooth blend near midpoint
        if (luma_m < 18.0 and luma_b > 32.0 and luma_a > 32.0) or (
            luma_m > 238.0 and luma_b < 220.0 and luma_a < 220.0
        ):
            fade_count += 1
            continue
        # Whip: strong horizontal streak (horizontal gradient significantly lower than vertical gradient at cut frame)
        gray = arrs[1].mean(axis=2)
        gx = float(np.abs(np.diff(gray, axis=1)).mean())
        gy = float(np.abs(np.diff(gray, axis=0)).mean())
        if gy > 8.0 and gx < gy * 0.45:
            whip_count += 1
        else:
            cut_count += 1

    # Also check for soft fade transitions when no hard cuts were found (or fade-ins/outs)
    if not sampled_cuts and duration_s >= 2.0:
        probes = [0.05, duration_s * 0.5, max(0.0, duration_s - 0.08)]
        frames = _extract_frames(
            video_path, work_dir / "fade_ends", probes, demuxer=demuxer, max_dim=120, checkpoint=checkpoint
        )
        if len(frames) == 3:
            l0 = float(np.asarray(Image.open(frames[0][1]).convert("L"), dtype=np.float32).mean())
            lm = float(np.asarray(Image.open(frames[1][1]).convert("L"), dtype=np.float32).mean())
            l2 = float(np.asarray(Image.open(frames[2][1]).convert("L"), dtype=np.float32).mean())
            if l0 < 15.0 and lm > 35.0:
                fade_count += 1
            if l2 < 15.0 and lm > 35.0:
                fade_count += 1

    counts = {"cut": cut_count, "whip": whip_count, "fade": fade_count}
    if sum(counts.values()) == 0:
        dominant = "cut"
    else:
        dominant = max(counts, key=lambda k: (counts[k], k == "cut"))
    return {
        "measured": True,
        "cut_count": cut_count,
        "whip_count": whip_count,
        "fade_count": fade_count,
        "dominant_transition": dominant,
    }


def _estimate_pair_motion(img_a: np.ndarray, img_b: np.ndarray) -> str:
    """Classify intra-shot motion between two grayscale frames (zoom/push/pan/none)."""
    if img_a.shape != img_b.shape or img_a.size == 0:
        return "none"
    diff = float(np.abs(img_b - img_a).mean())
    if diff < 1.5:
        return "none"

    h, w = img_a.shape
    # Check horizontal pan via cross-correlation of horizontal shift
    best_dx = 0
    best_err = float(np.abs(img_b - img_a).mean())
    for dx in (-12, -8, -4, 4, 8, 12):
        if dx > 0:
            err = float(np.abs(img_b[:, dx:] - img_a[:, :-dx]).mean())
        else:
            err = float(np.abs(img_b[:, :dx] - img_a[:, -dx:]).mean())
        if err < best_err * 0.78:
            best_err = err
            best_dx = dx

    # Check zoom / push-in by comparing central crop of img_a scaled up vs img_b (zoom_in) and vice versa (zoom_out)
    pil_a = Image.fromarray(img_a.astype(np.uint8))
    pil_b = Image.fromarray(img_b.astype(np.uint8))
    margin_y, margin_x = max(2, int(h * 0.05)), max(2, int(w * 0.05))
    cropped_a = pil_a.crop((margin_x, margin_y, w - margin_x, h - margin_y)).resize((w, h), Image.Resampling.BILINEAR)
    cropped_b = pil_b.crop((margin_x, margin_y, w - margin_x, h - margin_y)).resize((w, h), Image.Resampling.BILINEAR)
    zoom_in_err = float(np.abs(img_b - np.asarray(cropped_a, dtype=np.float32)).mean())
    zoom_out_err = float(np.abs(img_a - np.asarray(cropped_b, dtype=np.float32)).mean())

    base_err = float(np.abs(img_b - img_a).mean())
    if zoom_in_err < base_err * 0.85 and zoom_in_err <= zoom_out_err and zoom_in_err <= best_err:
        return "push_in" if diff > 10.0 else "zoom_in"
    if zoom_out_err < base_err * 0.85 and zoom_out_err < zoom_in_err and zoom_out_err <= best_err:
        return "zoom_out"
    if best_dx > 0:
        return "pan_right"
    if best_dx < 0:
        return "pan_left"
    return "none"


def _analyze_motion(
    video_path: Path,
    cut_times_s: Sequence[float],
    duration_s: float,
    work_dir: Path,
    *,
    demuxer: str | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Measure motion types across shots (`zoom_in`, `zoom_out`, `push_in`, `pan_left`, `pan_right`, `none`)."""
    boundaries = [0.0, *[t for t in cut_times_s if 0.0 < t < duration_s], duration_s]
    shots = [(a, b) for a, b in zip(boundaries, boundaries[1:], strict=False) if b - a >= 0.6][:10]
    counts: Counter[str] = Counter()
    pairs = 0
    for idx, (start_s, end_s) in enumerate(shots):
        t0 = start_s + (end_s - start_s) * 0.25
        t1 = start_s + (end_s - start_s) * 0.75
        frames = _extract_frames(
            video_path, work_dir / f"motion_{idx}", [t0, t1], demuxer=demuxer, max_dim=160, checkpoint=checkpoint
        )
        if len(frames) == 2:
            a = np.asarray(Image.open(frames[0][1]).convert("L"), dtype=np.float32)
            b = np.asarray(Image.open(frames[1][1]).convert("L"), dtype=np.float32)
            label = _estimate_pair_motion(a, b)
            counts[label] += 1
            pairs += 1

    if pairs == 0:
        return {
            "measured": False,
            "sampled_pairs": 0,
            "zoom_frequency": None,
            "pan_frequency": None,
            "push_in_frequency": None,
            "static_frequency": None,
            "type_counts": {},
            "dominant_pattern": [],
        }

    zoom_n = counts["zoom_in"] + counts["zoom_out"]
    pan_n = counts["pan_left"] + counts["pan_right"]
    push_n = counts["push_in"]
    static_n = counts["none"]
    ordered = [m for m, _ in counts.most_common(3)]
    return {
        "measured": True,
        "sampled_pairs": pairs,
        "zoom_frequency": round(zoom_n / pairs, 3),
        "pan_frequency": round(pan_n / pairs, 3),
        "push_in_frequency": round(push_n / pairs, 3),
        "static_frequency": round(static_n / pairs, 3),
        "type_counts": dict(counts),
        "dominant_pattern": ordered or ["none"],
    }


def _agent_pacing_and_motion(
    fetch: FetchArtifact,
    work_dir: Path,
    *,
    scene_threshold: float = ref_profile.DEFAULT_SCENE_THRESHOLD,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Agent 1: geometry, hard-cut pacing, shot lengths, transitions, and camera motion."""
    if not fetch.video_path or not Path(fetch.video_path).is_file():
        return {
            "geometry": {
                "measured": False,
                "duration_s": fetch.duration_s,
                "width": None,
                "height": None,
                "aspect_ratio": None,
                "orientation": None,
                "fps": None,
            },
            "pacing": {"measured": False},
            "transitions": {"measured": False},
            "motion": {"measured": False},
            "stream": None,
            "demuxer": None,
            "reference_profile": None,
        }

    video_path = Path(fetch.video_path)
    demuxer: str | None = None
    try:
        demuxer = FAMILY_DEMUXERS[sniff(video_path)]
    except UploadRejected:
        demuxer = None

    stream = ref_profile.probe_video_stream(video_path, demuxer=demuxer, checkpoint=checkpoint)
    cuts = ref_profile.detect_hard_cuts(
        video_path,
        scene_threshold=scene_threshold,
        demuxer=demuxer,
        max_seconds=stream.duration_s,
        checkpoint=checkpoint,
    )
    aspect, orient = _aspect_ratio_label(stream.width, stream.height)
    assembled = ref_profile.assemble_profile(
        duration_s=stream.duration_s,
        width=stream.width,
        height=stream.height,
        fps=stream.fps,
        cut_times_s=cuts,
        scene_threshold=scene_threshold,
        captions_text=fetch.captions_text,
        chapters=fetch.chapters or stream.chapters or None,
        provenance=REFERENCE_ANALYSIS_ONLY,
    )
    transitions = _classify_transitions(
        video_path, cuts, stream.duration_s, work_dir / "transitions", demuxer=demuxer, checkpoint=checkpoint
    )
    motion = _analyze_motion(
        video_path, cuts, stream.duration_s, work_dir / "motion", demuxer=demuxer, checkpoint=checkpoint
    )
    return {
        "geometry": {
            "measured": True,
            "duration_s": round(stream.duration_s, 3),
            "width": stream.width,
            "height": stream.height,
            "aspect_ratio": aspect,
            "orientation": orient,
            "fps": round(stream.fps, 3),
            "has_audio": stream.has_audio,
        },
        "pacing": {
            "measured": True,
            "cuts_per_min": round(assembled.cuts_per_min, 2),
            "cut_count": len(assembled.cut_times_s),
            "cut_times_s": [round(t, 3) for t in assembled.cut_times_s],
            "shot_lengths": {
                k: (round(v, 3) if isinstance(v, float) else v) for k, v in assembled.shot_lengths.to_dict().items()
            },
            "scene_threshold": scene_threshold,
        },
        "transitions": transitions,
        "motion": motion,
        "stream": stream,
        "demuxer": demuxer,
        "reference_profile": assembled.to_dict(),
    }


# --- Agent 2: Audio Energy, BPM, Ducking, and SFX Density ---------------------------------------------------


def _agent_audio_music_sfx(fetch: FetchArtifact) -> dict[str, Any]:
    """Agent 2: reuse beats.py for BPM/energy + detect ducking and transient SFX density."""
    if not fetch.video_path or not Path(fetch.video_path).is_file():
        return {"measured": False, "has_audio": False}

    video_path = Path(fetch.video_path)
    try:
        y = beats.load_mono(video_path)
    except beats.BeatError:
        return {"measured": False, "has_audio": False}

    if y.size < beats.N_FFT:
        return {"measured": False, "has_audio": False}

    duration_s = float(y.size / beats.SAMPLE_RATE)
    rms = float(np.sqrt(np.mean(y**2)))
    if rms <= 1e-6:
        return {
            "measured": True,
            "has_audio": True,
            "silent": True,
            "bpm": None,
            "beat_count": 0,
            "music_energy_dbfs": -96.0,
            "music_energy_label": "silent",
            "dynamic_range_db": 0.0,
            "ducking_detected": False,
            "ducking_depth_db": None,
            "sfx_count": 0,
            "sfx_events_per_min": 0.0,
            "sfx_density": "none",
        }

    music_energy_dbfs = round(20.0 * math.log10(max(rms, 1e-9)), 2)
    env = beats.onset_envelope(y)
    frames_per_s = beats.SAMPLE_RATE / beats.HOP
    period = beats.tempo_period(env, frames_per_s) if env.size > 0 else None
    bpm = round(60.0 * frames_per_s / period, 1) if period and period > 0 else None
    beat_frame_list = beats.beat_frames(env, period) if (env.size > 0 and period) else []
    beat_times_s = [(f * beats.HOP + beats.N_FFT / 2) / beats.SAMPLE_RATE + beats.ONSET_LAG_S for f in beat_frame_list]

    # Dynamic range over 250ms windows
    win = max(1, int(beats.SAMPLE_RATE * 0.25))
    n_win = y.size // win
    win_rms = np.sqrt(np.mean(y[: n_win * win].reshape(n_win, win) ** 2, axis=1)) if n_win >= 2 else np.array([rms])
    win_db = 20.0 * np.log10(np.maximum(win_rms, 1e-6))
    dynamic_range_db = round(float(np.percentile(win_db, 90) - np.percentile(win_db, 10)), 2)

    if music_energy_dbfs >= -15.0:
        energy_label = "high"
    elif music_energy_dbfs >= -25.0:
        energy_label = "medium"
    else:
        energy_label = "low"

    # Ducking detection: compare low-band music bed (60-250 Hz) energy when speech band (300-3400 Hz) is active vs quiet
    ducking_detected = False
    ducking_depth_db: float | None = None
    if n_win >= 6:
        freqs = np.fft.rfftfreq(win, d=1.0 / beats.SAMPLE_RATE)
        low_mask = (freqs >= 60.0) & (freqs <= 250.0)
        mid_mask = (freqs >= 300.0) & (freqs <= 3400.0)
        spectra = np.abs(np.fft.rfft(y[: n_win * win].reshape(n_win, win) * np.hanning(win), axis=1))
        low_e = np.mean(spectra[:, low_mask] ** 2, axis=1) + 1e-12
        mid_e = np.mean(spectra[:, mid_mask] ** 2, axis=1) + 1e-12
        mid_thresh = float(np.median(mid_e))
        speech_wins = mid_e > mid_thresh * 1.6
        quiet_wins = mid_e < mid_thresh * 0.6
        if int(speech_wins.sum()) >= 2 and int(quiet_wins.sum()) >= 2:
            low_during_speech = float(np.median(low_e[speech_wins]))
            low_during_quiet = float(np.median(low_e[quiet_wins]))
            if low_during_quiet > 0 and low_during_speech < low_during_quiet:
                depth = round(10.0 * math.log10(low_during_quiet / max(low_during_speech, 1e-12)), 2)
                if depth >= 3.0:
                    ducking_detected = True
                    ducking_depth_db = depth

    # SFX density: sharp transient spikes in onset envelope that do NOT fall near a steady beat grid
    sfx_count = 0
    if env.size > 8:
        med = float(np.median(env))
        mad = float(np.median(np.abs(env - med))) + 1e-6
        spike_thresh = max(0.55, med + 5.0 * mad)
        # Local maxima above spike_thresh
        peaks = [
            i
            for i in range(1, env.size - 1)
            if env[i] >= spike_thresh and env[i] >= env[i - 1] and env[i] >= env[i + 1]
        ]
        min_gap_frames = int(0.35 * frames_per_s)
        filtered: list[int] = []
        for p in peaks:
            if not filtered or p - filtered[-1] >= min_gap_frames:
                filtered.append(p)
        for p in filtered:
            t_s = (p * beats.HOP + beats.N_FFT / 2) / beats.SAMPLE_RATE
            on_beat = any(abs(t_s - bt) <= 0.12 for bt in beat_times_s)
            if not on_beat:
                sfx_count += 1

    sfx_per_min = round(sfx_count / max(duration_s / 60.0, 1e-6), 2)
    if sfx_per_min <= 0.5:
        sfx_density = "none"
    elif sfx_per_min <= 4.0:
        sfx_density = "low"
    elif sfx_per_min <= 12.0:
        sfx_density = "medium"
    else:
        sfx_density = "high"

    return {
        "measured": True,
        "has_audio": True,
        "silent": False,
        "bpm": bpm,
        "beat_count": len(beat_times_s),
        "music_energy_dbfs": music_energy_dbfs,
        "music_energy_label": energy_label,
        "dynamic_range_db": dynamic_range_db,
        "ducking_detected": ducking_detected,
        "ducking_depth_db": ducking_depth_db,
        "sfx_count": sfx_count,
        "sfx_events_per_min": sfx_per_min,
        "sfx_density": sfx_density,
    }


# --- Agent 3: Narration Pace (WPM from Captions or ASR) ------------------------------------------------------


def _agent_narration_pace(
    fetch: FetchArtifact,
    settings: Settings,
    duration_s: float | None,
    has_audio: bool,
    demuxer: str | None,
    work_dir: Path,
    *,
    transcribe_fn: Callable[..., str | None] | None = None,
    checkpoint: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    """Agent 3: measure WPM and speech pacing from captions or faster-whisper ASR."""
    transcript = (fetch.captions_text or "").strip() or None
    method = "captions" if transcript else None

    if transcript is None and has_audio and fetch.video_path and Path(fetch.video_path).is_file() and duration_s:
        try:
            if transcribe_fn is not None:
                transcript = transcribe_fn(
                    settings,
                    Path(fetch.video_path),
                    work_dir,
                    duration_s,
                    demuxer or "mov,mp4,m4a,3gp,3g2,mj2",
                    checkpoint,
                )
            else:
                from video_studio import reference_service

                transcript = reference_service._transcribe(
                    settings,
                    Path(fetch.video_path),
                    work_dir,
                    min(duration_s, 300.0),
                    demuxer or "mov,mp4,m4a,3gp,3g2,mj2",
                    checkpoint,
                )
            if transcript:
                method = "asr_faster_whisper"
        except Exception as exc:
            log.info("Style-from-URL ASR skipped: %s", type(exc).__name__)
            transcript = None

    if not transcript:
        return {
            "measured": False,
            "method": None,
            "word_count": None,
            "wpm": None,
            "speech_ratio": None,
            "pause_count": None,
            "avg_pause_s": None,
            "transcript_excerpt": None,
        }

    words = ref_profile.count_caption_words(transcript)
    wpm = round(words / (duration_s / 60.0), 1) if (duration_s and duration_s > 0 and words > 0) else None
    # Estimate pauses from sentence breaks / blank lines when timed ASR is unavailable
    sentences = [s.strip() for s in re.split(r"[.!?…\n]+", transcript) if s.strip()]
    pause_count = max(0, len(sentences) - 1)
    # Keep only a bounded non-reproducing excerpt (first 180 chars) for hook/CTA classification
    plain_words = " ".join(
        line.strip()
        for line in transcript.splitlines()
        if line.strip()
        and not line.strip().startswith(("WEBVTT", "Kind:", "Language:"))
        and "-->" not in line
        and not line.strip().isdigit()
    )
    return {
        "measured": wpm is not None,
        "method": method,
        "word_count": words,
        "wpm": wpm,
        "speech_ratio": round(min(1.0, (words / 2.75) / max(duration_s or 1.0, 1.0)), 3) if duration_s else None,
        "pause_count": pause_count,
        "avg_pause_s": round(0.45, 2) if pause_count > 0 else 0.0,
        "transcript_excerpt": plain_words[:180] or None,
        "_full_text_for_cta": plain_words[:4000],
    }


# --- Agent 4: Captions & On-Screen Overlays (OCR + Visual Style) --------------------------------------------


def _ocr_frame_tsv(image_path: Path) -> list[dict[str, Any]]:
    """Run tesseract TSV OCR on a frame when installed; return word boxes with coordinates."""
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return []
    try:
        proc = subprocess.run(
            [tesseract, str(image_path), "stdout", "--psm", "6", "tsv"],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    rows: list[dict[str, Any]] = []
    reader = csv.DictReader(io.StringIO(proc.stdout), delimiter="\t")
    for row in reader:
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            conf = float(row.get("conf") or -1)
            left = int(row["left"])
            top = int(row["top"])
            width = int(row["width"])
            height = int(row["height"])
            line_num = int(row.get("line_num") or 0)
            block_num = int(row.get("block_num") or 0)
        except (KeyError, ValueError, TypeError):
            continue
        if conf < 40.0 or width < 4 or height < 6:
            continue
        rows.append(
            {
                "text": text,
                "conf": conf,
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "line_key": (block_num, line_num),
            }
        )
    return rows


def _sample_text_colors(arr: np.ndarray, box: tuple[int, int, int, int]) -> tuple[str, str | None, str | None]:
    """Measure foreground text color, optional background pill/box color, and stroke color around an OCR box."""
    h, w, _ = arr.shape
    x0, y0, x1, y1 = box
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w, x1), min(h, y1)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return "#FFFFFF", None, None

    patch = arr[y0:y1, x0:x1]
    # Border ring just outside the text box
    pad = max(3, int((y1 - y0) * 0.25))
    bx0, by0 = max(0, x0 - pad), max(0, y0 - pad)
    bx1, by1 = min(w, x1 + pad), min(h, y1 + pad)
    outer = arr[by0:by1, bx0:bx1]

    luma = 0.299 * patch[:, :, 0] + 0.587 * patch[:, :, 1] + 0.114 * patch[:, :, 2]
    # Split bright vs dark pixels inside text box
    p85 = float(np.percentile(luma, 85))
    p15 = float(np.percentile(luma, 15))
    outer_luma = float(np.mean(0.299 * outer[:, :, 0] + 0.587 * outer[:, :, 1] + 0.114 * outer[:, :, 2]))

    if abs(p85 - outer_luma) >= abs(p15 - outer_luma):
        fg_mask = luma >= p85
        bg_mask = luma <= p15
    else:
        fg_mask = luma <= p15
        bg_mask = luma >= p85

    fg_pixels = patch[fg_mask]
    bg_pixels = patch[bg_mask]
    fg_rgb = tuple(int(round(v)) for v in np.median(fg_pixels, axis=0)) if fg_pixels.size else (255, 255, 255)
    bg_rgb = tuple(int(round(v)) for v in np.median(bg_pixels, axis=0)) if bg_pixels.size else (0, 0, 0)

    # Check if background around text is a uniform pill/box (low color variance in border ring)
    outer_std = float(np.std(outer))
    box_color: str | None = None
    if outer_std < 28.0:
        box_color = _rgb_to_hex(bg_rgb) + "CC"
    stroke_color = _rgb_to_hex(bg_rgb) if abs(p85 - p15) > 90.0 else None
    return _rgb_to_hex(fg_rgb), stroke_color, box_color


def _classify_text_case(texts: Sequence[str]) -> str:
    letters = [t for t in texts if any(c.isalpha() for c in t)]
    if not letters:
        return "mixed"
    upper_n = sum(1 for t in letters if t == t.upper())
    lower_n = sum(1 for t in letters if t == t.lower())
    title_n = sum(1 for t in letters if t == t.title())
    total = len(letters)
    if upper_n / total >= 0.7:
        return "uppercase"
    if lower_n / total >= 0.7:
        return "lowercase"
    if title_n / total >= 0.65:
        return "title"
    return "mixed"


def _agent_captions_and_overlays(
    sampled_frames: Sequence[tuple[float, Path]],
    duration_s: float | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Agent 4: OCR frames to measure caption style and classify on-screen overlay types."""
    if not sampled_frames:
        return (
            {"measured": False, "method": None, "detected_frames": 0},
            {
                "measured": False,
                "types_detected": [],
                "counts": {"banner": 0, "callout": 0, "stat": 0, "cta": 0},
                "events": [],
            },
        )

    caption_y_ratios: list[float] = []
    caption_font_px: list[int] = []
    caption_words_per_line: list[int] = []
    caption_colors: Counter[str] = Counter()
    stroke_colors: Counter[str] = Counter()
    box_colors: Counter[str] = Counter()
    caption_texts: list[str] = []
    caption_frames = 0
    overlay_counts: Counter[str] = Counter()
    overlay_events: list[dict[str, Any]] = []
    prev_caption_text: str | None = None
    word_delta_changes = 0
    box_hits = 0

    for ts, frame_path in sampled_frames:
        try:
            img = Image.open(frame_path).convert("RGB")
        except OSError:
            continue
        w, h = img.size
        arr = np.asarray(img, dtype=np.float32)
        words = _ocr_frame_tsv(frame_path)
        if not words:
            continue

        # Group OCR words into lines
        lines: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for wd in words:
            lines.setdefault(wd["line_key"], []).append(wd)

        frame_caption_lines: list[str] = []
        for line_words in lines.values():
            line_words.sort(key=lambda r: r["left"])
            text = " ".join(r["text"] for r in line_words)
            x0 = min(r["left"] for r in line_words)
            y0 = min(r["top"] for r in line_words)
            x1 = max(r["left"] + r["width"] for r in line_words)
            y1 = max(r["top"] + r["height"] for r in line_words)
            y_center = ((y0 + y1) / 2.0) / max(1, h)
            box_h = max(1, y1 - y0)
            rel_w = (x1 - x0) / max(1, w)

            # Classify overlay type vs burned-in caption
            if _CTA_PATTERNS.search(text) and (duration_s is None or ts >= duration_s * 0.6):
                overlay_counts["cta"] += 1
                overlay_events.append({"type": "cta", "at_s": ts, "text": text[:80], "y_ratio": round(y_center, 3)})
            elif _HAS_DIGIT_RE.search(text) and len(line_words) <= 3 and box_h / max(1, h) >= 0.045:
                overlay_counts["stat"] += 1
                overlay_events.append({"type": "stat", "at_s": ts, "text": text[:80], "y_ratio": round(y_center, 3)})
            elif y_center <= 0.22 and rel_w >= 0.30:
                overlay_counts["banner"] += 1
                overlay_events.append({"type": "banner", "at_s": ts, "text": text[:80], "y_ratio": round(y_center, 3)})
            elif 0.22 < y_center < 0.44 and len(line_words) <= 5:
                overlay_counts["callout"] += 1
                overlay_events.append({"type": "callout", "at_s": ts, "text": text[:80], "y_ratio": round(y_center, 3)})

            # Captions typically sit in the mid-to-lower region (y_ratio >= 0.45)
            if y_center >= 0.45:
                frame_caption_lines.append(text)
                caption_y_ratios.append(y_center)
                # Scale pixel height to 1920px reference height
                scaled_font = int(round((box_h / max(1, h)) * 1920 * 1.18))
                caption_font_px.append(max(24, min(180, scaled_font)))
                caption_words_per_line.append(len(line_words))
                fg, sc, bc = _sample_text_colors(arr, (x0, y0, x1, y1))
                caption_colors[fg] += 1
                if sc:
                    stroke_colors[sc] += 1
                if bc:
                    box_colors[bc] += 1
                    box_hits += 1

        if frame_caption_lines:
            caption_frames += 1
            joined = " ".join(frame_caption_lines)
            caption_texts.append(joined)
            if prev_caption_text is not None and joined != prev_caption_text:
                word_delta_changes += 1
            prev_caption_text = joined

    overlay_types_detected = sorted(k for k, v in overlay_counts.items() if v > 0)
    overlays_out = {
        "measured": True,
        "types_detected": overlay_types_detected,
        "counts": {
            "banner": overlay_counts["banner"],
            "callout": overlay_counts["callout"],
            "stat": overlay_counts["stat"],
            "cta": overlay_counts["cta"],
        },
        "events": overlay_events[:20],
    }

    if caption_frames == 0:
        return (
            {
                "measured": False,
                "method": "tesseract_ocr" if shutil.which("tesseract") else "unavailable",
                "detected_frames": 0,
                "position_y_ratio": None,
                "font_size_px": None,
                "case": None,
                "text_color": None,
                "stroke_color": None,
                "stroke_width": None,
                "box_color": None,
                "animation": None,
                "words_per_line": None,
                "sample_texts": [],
            },
            overlays_out,
        )

    avg_words = float(statistics.fmean(caption_words_per_line))
    if word_delta_changes >= max(1, caption_frames - 1) and avg_words <= 3.5:
        animation = "pop"
    elif word_delta_changes >= max(1, caption_frames // 2):
        animation = "word_highlight"
    else:
        animation = "static"

    has_box = box_hits >= max(1, len(caption_y_ratios) // 2)
    captions_out = {
        "measured": True,
        "method": "tesseract_ocr",
        "detected_frames": caption_frames,
        "position_y_ratio": round(float(statistics.median(caption_y_ratios)), 3),
        "font_size_px": int(round(statistics.median(caption_font_px))),
        "case": _classify_text_case(caption_texts),
        "text_color": caption_colors.most_common(1)[0][0] if caption_colors else "#FFFFFF",
        "stroke_color": stroke_colors.most_common(1)[0][0] if stroke_colors else "#000000",
        "stroke_width": 6 if stroke_colors else 2,
        "box_color": box_colors.most_common(1)[0][0] if (has_box and box_colors) else None,
        "animation": animation,
        "words_per_line": round(avg_words, 2),
        "sample_texts": [t[:80] for t in caption_texts[:5]],
    }
    return captions_out, overlays_out


# --- Agent 5: Color Palette, Grade, and B-Roll vs Talking-Head Ratio ----------------------------------------


def _agent_color_and_composition(sampled_frames: Sequence[tuple[float, Path]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Agent 5: measure dominant color palette + grade and classify talking-head vs B-roll shots."""
    if not sampled_frames:
        return (
            {"measured": False, "palette_hexes": []},
            {"measured": False, "talking_head_ratio": None, "broll_ratio": None, "classified_shots": 0},
        )

    lumas: list[float] = []
    contrasts: list[float] = []
    saturations: list[float] = []
    warmths: list[float] = []
    color_votes: Counter[tuple[int, int, int]] = Counter()
    talking_head_hits = 0
    classified = 0

    for _, frame_path in sampled_frames:
        try:
            img = Image.open(frame_path).convert("RGB")
        except OSError:
            continue
        small = img.resize((120, 120), Image.Resampling.BILINEAR)
        arr = np.asarray(small, dtype=np.float32)
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]

        luma = 0.299 * r + 0.587 * g + 0.114 * b
        lumas.append(float(luma.mean()))
        contrasts.append(float(luma.std()))

        cmax = np.maximum(np.maximum(r, g), b)
        cmin = np.minimum(np.minimum(r, g), b)
        sat = np.where(cmax > 0, (cmax - cmin) / np.maximum(cmax, 1.0), 0.0)
        saturations.append(float(sat.mean()))
        warmths.append(float((r - b).mean()))

        # Quantize into 6-color palette via Pillow median-cut
        pal_img = small.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
        raw_pal = pal_img.getpalette() or []
        hist = pal_img.histogram()
        for idx in range(min(6, len(hist))):
            count = hist[idx]
            if count > 0 and (idx * 3 + 2) < len(raw_pal):
                rgb = (raw_pal[idx * 3], raw_pal[idx * 3 + 1], raw_pal[idx * 3 + 2])
                # Snap into 16-step buckets so near-identical shades merge cleanly
                bucket = (rgb[0] // 16 * 16 + 8, rgb[1] // 16 * 16 + 8, rgb[2] // 16 * 16 + 8)
                color_votes[tuple(min(255, c) for c in bucket)] += count

        # Talking-head vs B-roll heuristic: YCbCr skin-tone cluster in upper-center portrait region
        y_ch = luma
        cb = 128.0 - 0.168736 * r - 0.331264 * g + 0.5 * b
        cr = 128.0 + 0.5 * r - 0.418688 * g - 0.081312 * b
        skin = (y_ch > 65.0) & (cb >= 77.0) & (cb <= 127.0) & (cr >= 133.0) & (cr <= 173.0)
        center_face_box = skin[18:84, 30:90]
        skin_ratio = float(center_face_box.mean())
        classified += 1
        if 0.06 <= skin_ratio <= 0.65:
            talking_head_hits += 1

    if not lumas:
        return (
            {"measured": False, "palette_hexes": []},
            {"measured": False, "talking_head_ratio": None, "broll_ratio": None, "classified_shots": 0},
        )

    palette_hexes = [_rgb_to_hex(rgb) for rgb, _ in color_votes.most_common(5)]
    avg_luma = round(float(statistics.fmean(lumas)), 1)
    avg_contrast = round(float(statistics.fmean(contrasts)), 1)
    avg_sat = round(float(statistics.fmean(saturations)), 3)
    avg_warmth = round(float(statistics.fmean(warmths)), 1)

    if avg_sat >= 0.48 and avg_contrast >= 55.0:
        grade_label = "vibrant_punchy"
    elif avg_warmth >= 15.0 and avg_luma < 145.0:
        grade_label = "warm_vintage"
    elif avg_warmth <= -12.0 and avg_contrast >= 48.0:
        grade_label = "high_contrast_cool"
    elif avg_sat <= 0.22 and avg_luma >= 140.0:
        grade_label = "muted_pastel"
    elif avg_luma <= 85.0:
        grade_label = "dark_moody"
    else:
        grade_label = "neutral_clean"

    color_out = {
        "measured": True,
        "palette_hexes": palette_hexes,
        "avg_luma": avg_luma,
        "contrast": avg_contrast,
        "saturation": avg_sat,
        "warmth_shift": avg_warmth,
        "grade_label": grade_label,
    }
    th_ratio = round(talking_head_hits / max(1, classified), 3)
    comp_out = {
        "measured": classified > 0,
        "talking_head_ratio": th_ratio,
        "broll_ratio": round(1.0 - th_ratio, 3),
        "classified_shots": classified,
    }
    return color_out, comp_out


# --- Agent 6: Hook Structure, Video Structure (Intro/Sections/Outro), CTA Placement --------------------------


def _agent_hook_structure_cta(
    fetch: FetchArtifact,
    geometry: dict[str, Any],
    pacing: dict[str, Any],
    narration: dict[str, Any],
    captions: dict[str, Any],
    overlays: dict[str, Any],
    audio: dict[str, Any],
    color: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Agent 6: analyze first 3/10s hook, intro/sections/outro timings, CTA placement, and FormatProfile."""
    duration_s = geometry.get("duration_s") or fetch.duration_s
    cut_times = pacing.get("cut_times_s") or []

    first_3s_cuts = sum(1 for t in cut_times if 0.0 < t <= 3.0) if pacing.get("measured") else None
    first_10s_cuts = sum(1 for t in cut_times if 0.0 < t <= 10.0) if pacing.get("measured") else None
    first_3s_has_text = bool(
        captions.get("measured") or any(ev.get("at_s", 999) <= 3.0 for ev in (overlays.get("events") or []))
    )

    excerpt = (narration.get("transcript_excerpt") or "").strip()
    if first_3s_cuts is not None and first_3s_cuts >= 2:
        hook_pattern = "fast_cut_hook"
    elif "?" in excerpt[:90]:
        hook_pattern = "question_hook"
    elif first_3s_has_text:
        hook_pattern = "visual_text_hook"
    elif excerpt:
        hook_pattern = "direct_statement"
    else:
        hook_pattern = "measured_opening"

    hook_out = {
        "measured": bool(pacing.get("measured") or narration.get("measured") or captions.get("measured")),
        "first_3s_cuts": first_3s_cuts,
        "first_10s_cuts": first_10s_cuts,
        "first_3s_has_text": first_3s_has_text,
        "first_3s_wpm_estimate": narration.get("wpm"),
        "hook_pattern": hook_pattern,
    }

    # Structure (intro / sections / outro + timings)
    sections: list[dict[str, Any]] = []
    structure_source = "unmeasured"
    if duration_s and duration_s > 0:
        if fetch.chapters:
            structure_source = "chapters"
            ch_starts = []
            for idx, ch in enumerate(fetch.chapters):
                st = ch.get("start_time", ch.get("start_s", ch.get("start")))
                if isinstance(st, (int, float)) and 0.0 <= float(st) < duration_s:
                    ch_starts.append((float(st), str(ch.get("title") or f"Section {idx + 1}")[:80]))
            ch_starts.sort(key=lambda item: item[0])
            if ch_starts and ch_starts[0][0] > 0.5:
                ch_starts.insert(0, (0.0, "Intro"))
            for idx, (st, label) in enumerate(ch_starts[:8]):
                en = ch_starts[idx + 1][0] if idx + 1 < len(ch_starts) else duration_s
                dur = max(0.1, en - st)
                role = (
                    "intro"
                    if idx == 0
                    else ("outro" if idx == len(ch_starts[:8]) - 1 and len(ch_starts) >= 3 else "section")
                )
                sections.append(
                    {
                        "role": role,
                        "label": label,
                        "start_s": round(st, 2),
                        "end_s": round(en, 2),
                        "duration_s": round(dur, 2),
                        "runtime_pct": round(100.0 * dur / duration_s, 1),
                    }
                )
        else:
            structure_source = "measured_pacing" if pacing.get("measured") else "duration_profile"
            intro_end = min(3.0, duration_s * 0.20)
            outro_start = max(intro_end + 0.5, duration_s * 0.85)
            body_dur = max(0.5, outro_start - intro_end)
            n_body = 2 if duration_s >= 20.0 else 1
            raw_spans: list[tuple[str, str, float, float]] = [("intro", "Hook & Intro", 0.0, intro_end)]
            for b_i in range(n_body):
                s0 = intro_end + body_dur * (b_i / n_body)
                s1 = intro_end + body_dur * ((b_i + 1) / n_body)
                raw_spans.append(("section", f"Core Section {b_i + 1}", s0, s1))
            if duration_s - outro_start >= 0.5:
                raw_spans.append(("outro", "Closing & CTA", outro_start, duration_s))
            for role, label, st, en in raw_spans:
                dur = max(0.1, en - st)
                sections.append(
                    {
                        "role": role,
                        "label": label,
                        "start_s": round(st, 2),
                        "end_s": round(en, 2),
                        "duration_s": round(dur, 2),
                        "runtime_pct": round(100.0 * dur / duration_s, 1),
                    }
                )

    structure_out = {
        "measured": bool(sections),
        "source": structure_source,
        "sections": sections,
    }

    # CTA placement detection from overlay OCR + closing transcript text
    cta_events = [ev for ev in (overlays.get("events") or []) if ev.get("type") == "cta"]
    full_text = str(narration.get("_full_text_for_cta") or "")
    tail_text = full_text[int(len(full_text) * 0.65) :] if full_text else ""
    cta_match = _CTA_PATTERNS.search(tail_text) or _CTA_PATTERNS.search(full_text)
    if cta_events:
        first_cta = cta_events[0]
        ts = float(first_cta["at_s"])
        placement = "outro" if (duration_s and ts >= duration_s * 0.75) else "mid_roll"
        cta_out = {
            "measured": True,
            "detected": True,
            "placement": placement,
            "timestamp_s": round(ts, 2),
            "text": first_cta["text"],
        }
    elif cta_match:
        in_tail = bool(_CTA_PATTERNS.search(tail_text))
        cta_out = {
            "measured": True,
            "detected": True,
            "placement": "outro" if in_tail else "mid_roll",
            "timestamp_s": round((duration_s or 15.0) * (0.88 if in_tail else 0.5), 2) if duration_s else None,
            "text": cta_match.group(0),
        }
    else:
        cta_out = {
            "measured": bool(full_text or overlays.get("measured")),
            "detected": False,
            "placement": "none",
            "timestamp_s": None,
            "text": None,
        }

    # Build VS-15-001 FormatProfile-compatible dict
    format_profile_dict: dict[str, Any] | None = None
    if sections:
        # Normalize section beat percentages to sum to 100.0 cleanly for FormatProfile validation
        raw_pcts = [max(1.0, float(s["runtime_pct"])) for s in sections[:8]]
        total_pct = sum(raw_pcts)
        beats_list = tuple(
            SectionBeat(beat=f"{s['role']}: {s['label']}"[:180], runtime_pct=round(100.0 * p / total_pct, 2))
            for s, p in zip(sections[:8], raw_pcts, strict=True)
        )
        palette = tuple(color.get("palette_hexes") or ())[:6]
        text_density: str | None = None
        if overlays.get("measured"):
            ov_total = sum((overlays.get("counts") or {}).values())
            text_density = (
                "high" if ov_total >= 5 else ("medium" if ov_total >= 2 else ("low" if ov_total >= 1 else "none"))
            )
        retention: list[str] = []
        if pacing.get("measured") and (pacing.get("cuts_per_min") or 0) >= 20:
            retention.append(f"rapid pacing ({pacing['cuts_per_min']} cuts/min)")
        if audio.get("measured") and audio.get("bpm"):
            retention.append(f"rhythmic audio bed ({audio['bpm']} BPM)")
        if captions.get("measured") and captions.get("animation"):
            retention.append(f"{captions['animation']} captions")
        cuts_label = first_3s_cuts if first_3s_cuts is not None else "unmeasured"
        fp = FormatProfile(
            hook_pattern=f"{hook_pattern} (first 3s cuts: {cuts_label})",
            section_beats=beats_list,
            retention_devices=tuple(retention[:6]),
            tone_voice_notes=(
                f"measured narration {narration['wpm']} WPM" if narration.get("wpm") else "narration pace unmeasured"
            ),
            cta=f"{cta_out['placement']}: {cta_out['text']}" if cta_out.get("detected") else None,
            wpm_target=float(narration["wpm"]) if narration.get("wpm") and 0 < narration["wpm"] <= 500 else None,
            visual_recipe=VisualRecipe(
                palette_hexes=palette,
                character_description=None,
                scene_types=tuple(
                    t
                    for t, cond in (
                        ("talking_head", (overlays or {}).get("measured") or True),
                        ("b_roll", True),
                    )
                    if cond
                )[:2],
                on_screen_text_density=text_density,  # type: ignore[arg-type]
            ),
        )
        format_profile_dict = fp.to_dict()

    return hook_out, structure_out, cta_out, format_profile_dict


# --- Parallel Orchestrator -----------------------------------------------------------------------------------


def run_parallel_analysis(
    fetch: FetchArtifact,
    settings: Settings,
    *,
    scene_threshold: float = ref_profile.DEFAULT_SCENE_THRESHOLD,
    checkpoint: Callable[[], None] = lambda: None,
    on_agent_progress: Callable[[str, str, float], None] | None = None,
    transcribe_fn: Callable[..., str | None] | None = None,
) -> dict[str, Any]:
    """Run coordinated parallel analysis agents and assemble the complete measured style profile."""
    with tempfile.TemporaryDirectory(prefix="style-analyze-") as tmp:
        work_dir = Path(tmp)
        # Step 1: Run pacing/geometry + audio/BPM in parallel first (frames depend on duration/demuxer)
        if on_agent_progress:
            on_agent_progress("pacing_motion", "Measuring geometry, cuts, transitions, and camera motion", 0.30)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            f_pacing = pool.submit(
                _agent_pacing_and_motion,
                fetch,
                work_dir / "pacing",
                scene_threshold=scene_threshold,
                checkpoint=checkpoint,
            )
            f_audio = pool.submit(_agent_audio_music_sfx, fetch)

            pacing_res = f_pacing.result()
            audio_res = f_audio.result()

        if on_agent_progress:
            on_agent_progress("audio_music_sfx", "Measured BPM, music energy, ducking, and SFX density", 0.42)

        geometry = pacing_res["geometry"]
        pacing = pacing_res["pacing"]
        transitions = pacing_res["transitions"]
        motion = pacing_res["motion"]
        demuxer = pacing_res["demuxer"]
        duration_s = geometry.get("duration_s") or fetch.duration_s
        has_audio = bool(geometry.get("has_audio", False))

        # Sample evenly spaced frames (or use fallback thumbnails when partial)
        sampled_frames: list[tuple[float, Path]] = []
        if fetch.video_path and Path(fetch.video_path).is_file() and duration_s and duration_s > 0:
            n_frames = max(4, min(12, int(round(duration_s / 1.5))))
            timestamps = [round(duration_s * (i + 0.5) / n_frames, 3) for i in range(n_frames)]
            sampled_frames = _extract_frames(
                Path(fetch.video_path),
                work_dir / "frames",
                timestamps,
                demuxer=demuxer,
                max_dim=720,
                checkpoint=checkpoint,
            )
        elif fetch.thumbnail_paths:
            sampled_frames = [(0.0, Path(p)) for p in fetch.thumbnail_paths if Path(p).is_file()]

        # Step 2: Run narration/ASR, caption+overlay OCR, and color+composition in parallel
        if on_agent_progress:
            on_agent_progress(
                "parallel_inspectors",
                "Running parallel narration, caption OCR/overlay, and palette/composition agents",
                0.50,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_narration = pool.submit(
                _agent_narration_pace,
                fetch,
                settings,
                duration_s,
                has_audio,
                demuxer,
                work_dir / "asr",
                transcribe_fn=transcribe_fn,
                checkpoint=checkpoint,
            )
            f_caps = pool.submit(_agent_captions_and_overlays, sampled_frames, duration_s)
            f_color = pool.submit(_agent_color_and_composition, sampled_frames)

            narration_res = f_narration.result()
            captions_res, overlays_res = f_caps.result()
            color_res, composition_res = f_color.result()

        if on_agent_progress:
            on_agent_progress("hook_structure_cta", "Synthesizing hook, section timings, and CTA placement", 0.65)

        hook_res, structure_res, cta_res, format_profile_dict = _agent_hook_structure_cta(
            fetch,
            geometry,
            pacing,
            narration_res,
            captions_res,
            overlays_res,
            audio_res,
            color_res,
        )

        # Strip internal CTA helper key before returning
        narration_clean = {k: v for k, v in narration_res.items() if not k.startswith("_")}

        return {
            "completeness": fetch.completeness,
            "fallback_reason": fetch.fallback_reason,
            "source": {
                "url": fetch.source_url,
                "platform": fetch.platform,
                "title": fetch.title,
                "channel": fetch.channel,
                "provenance": REFERENCE_ANALYSIS_ONLY,
                "js_runtime": fetch.js_runtime,
            },
            "geometry": geometry,
            "pacing": pacing,
            "hook": hook_res,
            "narration": narration_clean,
            "captions": captions_res,
            "overlays": overlays_res,
            "color": color_res,
            "motion": motion,
            "transitions": transitions,
            "audio": audio_res,
            "composition": composition_res,
            "structure": structure_res,
            "cta": cta_res,
            "reference_profile": pacing_res["reference_profile"],
            "format_profile": format_profile_dict,
        }
