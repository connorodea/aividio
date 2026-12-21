#!/usr/bin/env python3
"""
format_spec — extract a reusable channel-bible (format spec) from a reference
YouTube video.

Output: specs/<video_id>.json with metrics like:
  • duration, avg_scene_length, scene_cuts
  • narration_wpm, total_words, transcript_segments
  • hook_text (first 30s), cta_text (last 60s)
  • chapter_beats: timestamped section starts
  • visual_palette: dominant RGB colors averaged across sampled frames
  • cadence_profile: distribution of pause lengths between transcript segments

Usage:
    ./format_spec.py <youtube_url> [--cache-video <path>] [--out specs/]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from PIL import Image

from video2pdf import (  # type: ignore
    detect_scene_changes,
    download_video,
    extract_frame,
    extract_video_id,
    fetch_metadata,
    fetch_transcript,
    hhmmss,
)


def quantize_color(rgb: tuple[int, int, int], step: int = 32) -> tuple[int, int, int]:
    return tuple((c // step) * step for c in rgb)  # type: ignore[return-value]


def dominant_palette(frames: list[Path], k: int = 5) -> list[dict]:
    """Crude dominant-color extraction by quantization. Good enough for style fingerprinting."""
    bucket: Counter = Counter()
    for fp in frames:
        try:
            with Image.open(fp) as im:
                im = im.convert("RGB").resize((64, 36))
                for px in im.get_flattened_data():
                    bucket[quantize_color(px)] += 1
        except Exception:
            continue
    total = sum(bucket.values()) or 1
    top = bucket.most_common(k)
    return [
        {
            "rgb": list(rgb),
            "hex": "#{:02x}{:02x}{:02x}".format(*rgb),
            "share": round(count / total, 4),
        }
        for rgb, count in top
    ]


def compute_cadence(transcript: list[dict]) -> dict:
    """Pause distribution between consecutive transcript segments."""
    gaps = []
    for a, b in zip(transcript, transcript[1:]):
        a_end = float(a["start"]) + float(a["duration"])
        gap = max(0.0, float(b["start"]) - a_end)
        gaps.append(gap)
    if not gaps:
        return {"median_gap_s": 0, "p90_gap_s": 0, "long_pauses": 0}
    gaps_sorted = sorted(gaps)
    p = lambda q: gaps_sorted[min(int(q * len(gaps_sorted)), len(gaps_sorted) - 1)]
    return {
        "median_gap_s": round(statistics.median(gaps), 3),
        "p90_gap_s": round(p(0.9), 3),
        "p99_gap_s": round(p(0.99), 3),
        "long_pauses": sum(1 for g in gaps if g >= 1.5),
    }


def detect_chapter_beats(transcript: list[dict], scene_times: list[float], min_gap: float = 2.0) -> list[dict]:
    """Best-effort chapter detection: scene cuts within ~3s of a long transcript pause."""
    beats = []
    pauses = []
    for a, b in zip(transcript, transcript[1:]):
        a_end = float(a["start"]) + float(a["duration"])
        gap = float(b["start"]) - a_end
        if gap >= min_gap:
            pauses.append(b["start"])
    for ts in pauses:
        near_cut = any(abs(ts - s) < 3.0 for s in scene_times)
        beats.append({"timestamp": round(ts, 2), "hhmmss": hhmmss(ts), "near_scene_cut": near_cut})
    return beats


def transcript_window(transcript: list[dict], start: float, end: float) -> str:
    parts = []
    for seg in transcript:
        s = float(seg["start"])
        if start <= s <= end:
            t = seg["text"].replace("\n", " ").strip()
            if t:
                parts.append(t)
    return " ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("url", help="YouTube URL of the reference video")
    ap.add_argument("--out", type=Path, default=Path("specs"), help="Output dir")
    ap.add_argument("--frames", type=int, default=24, help="Frames to sample for palette")
    ap.add_argument(
        "--scene", type=float, default=0.10, help="Scene-change threshold (default 0.10)"
    )
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    video_id = extract_video_id(args.url)
    workdir = Path(tempfile.mkdtemp(prefix=f"spec_{video_id}_"))
    print(f"[1/5] workdir: {workdir}")

    print("[2/5] metadata...")
    meta = fetch_metadata(args.url)
    print(f"      {meta.title} ({hhmmss(meta.duration)})")

    print("[3/5] downloading reference...")
    video = download_video(args.url, workdir)

    print("[4/5] transcript + scene detection...")
    transcript = fetch_transcript(video_id)
    scene_times = detect_scene_changes(video, args.scene)
    print(f"      segments={len(transcript)}  scene_cuts={len(scene_times)}")

    # palette sampling
    print(f"[5/5] sampling {args.frames} frames for palette...")
    palette_dir = workdir / "palette"
    palette_dir.mkdir(exist_ok=True)
    palette_frames = []
    step = max(meta.duration / (args.frames + 1), 1)
    for i in range(args.frames):
        t = step * (i + 1)
        fp = palette_dir / f"p{i:03d}.jpg"
        try:
            extract_frame(video, t, fp, width=320)
            if fp.exists() and fp.stat().st_size > 0:
                palette_frames.append(fp)
        except Exception:
            pass
    palette = dominant_palette(palette_frames)

    # text metrics
    total_words = sum(len(seg["text"].split()) for seg in transcript)
    minutes = max(meta.duration / 60.0, 0.001)
    wpm = total_words / minutes if total_words else 0

    spec = {
        "video_id": video_id,
        "source_url": meta.webpage_url,
        "title": meta.title,
        "channel": meta.uploader,
        "duration_s": meta.duration,
        "duration_hhmmss": hhmmss(meta.duration),
        "structure": {
            "scene_cuts": len(scene_times),
            "avg_scene_length_s": round(meta.duration / max(len(scene_times), 1), 2),
            "cuts_per_minute": round(len(scene_times) / minutes, 2),
        },
        "narration": {
            "total_words": total_words,
            "wpm": round(wpm, 1),
            "transcript_segments": len(transcript),
            "cadence": compute_cadence(transcript),
        },
        "hook": {
            "window_s": [0, 30],
            "text": transcript_window(transcript, 0, 30),
        },
        "cta_or_close": {
            "window_s": [max(meta.duration - 60, 0), meta.duration],
            "text": transcript_window(transcript, max(meta.duration - 60, 0), meta.duration),
        },
        "chapter_beats": detect_chapter_beats(transcript, scene_times),
        "visual_palette": palette,
        "metadata": {
            "tags": meta.tags[:30],
            "categories": meta.categories,
            "view_count": meta.view_count,
            "like_count": meta.like_count,
            "upload_date": meta.upload_date,
            "fps": meta.fps,
        },
        "derived_style_brief": derive_style_brief(meta, transcript, scene_times, palette, wpm),
    }

    out_path = args.out / f"{video_id}.json"
    out_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    print(f"\nSaved → {out_path}")
    return 0


def derive_style_brief(meta, transcript, scene_times, palette, wpm) -> dict:
    """Plain-English brief a script generator can consume."""
    avg_scene = meta.duration / max(len(scene_times), 1)
    pace = "slow" if wpm < 130 else "medium" if wpm < 160 else "fast"
    visual = "slow b-roll w/ long dissolves" if avg_scene > 20 else "medium-cut montage" if avg_scene > 8 else "fast-cut"
    tone_hint = "contemplative, philosophical" if wpm < 140 and avg_scene > 15 else "energetic, punchy"
    return {
        "narration_pace": pace,
        "narration_wpm_target": round(wpm),
        "visual_style": visual,
        "avg_scene_length_target_s": round(avg_scene, 1),
        "tone_hint": tone_hint,
        "duration_target_s": round(meta.duration),
        "open_with_hook": "Open with a probing question or vivid hypothetical in the first 15 seconds.",
        "structure_hint": "Long-form essayistic monologue. No on-screen presenter. Voiceover over slow b-roll.",
        "palette_hex": [p["hex"] for p in palette],
    }


if __name__ == "__main__":
    sys.exit(main())
