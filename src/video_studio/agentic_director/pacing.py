"""Pacing, motion-default, still-beat splitting, and deterministic pixel-pacing QC for Agentic Director.

Addresses live-run-3 pacing defects (15 s static AI illustration holds and slow/empty reveals):
  1. Max static hold <= 4.0 s:
     - Still / AI-illustration scenes receive eased Ken Burns push/pan motion (plus subtle parallax split
       when image resolution & texture allow) by default in both Chromium and Pillow renderers.
     - Single-still scenes longer than ~6.0 s are automatically split into 2+ visual beats:
       beat 1 keeps the primary still with Ken Burns/parallax, beat 2 overlays a code-drawn
       callout/data/quote card over the still, and beat 3+ generates a second AI image within budget
       (falling back gracefully to a contrasting code-drawn card when budget is tight or for real-person
       licensed archives).
  2. Reveal timing & deterministic pixel pacing checks:
     - Entrance animations must finish by `min(1.2 s, 25% of scene duration)`.
     - Frames must never be mostly empty after `0.8 s`.
     - Per-scene deterministic pixel QC measures frame-to-frame visual change (anchor-tracked static hold)
       and foreground "ink coverage"; flags `static_hold_exceeded` (> 4.0 s) and `near_empty_after_0.8s`
       as defects for the vision-critic / refine loop.
  3. Pacing summary:
     - Reports `median_shot_length_s`, `longest_static_hold_s`, `cuts_per_min`, and per-scene diagnostics
       for `production_log.json` and `run_summary.json`.
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

from video_studio import proc
from video_studio.agentic_director.models import StoryboardScene

MAX_STATIC_HOLD_S: float = 4.0
STILL_SPLIT_THRESHOLD_S: float = 6.0
MAX_ENTRANCE_REVEAL_S: float = 1.2
MAX_ENTRANCE_REVEAL_RATIO: float = 0.25
MAX_EMPTY_FRAME_S: float = 0.8

# Deterministic pixel-check thresholds (calibrated on 320x180 / 160x90 RGB analysis frames).
MIN_INK_COVERAGE: float = 0.015
INK_RGB_DELTA_THRESHOLD: int = 36
STATIC_CHANGE_THRESHOLD: float = 0.8
STATIC_CHANGED_PIXEL_RATIO_THRESHOLD: float = 0.005
STATIC_PIXEL_MANHATTAN_THRESHOLD: int = 18

STILL_SCENE_KINDS: frozenset[str] = frozenset({"ai_illustration", "licensed_archive", "stock"})
KEN_BURNS_PRESETS: tuple[str, ...] = (
    "push_right",
    "push_left",
    "pull_up",
    "pan_right",
    "pan_left",
)


def max_reveal_duration_s(scene_duration_s: float) -> float:
    """Return the maximum allowed entrance reveal duration: `min(1.2 s, 25% of scene)`."""
    dur = max(0.4, float(scene_duration_s))
    return round(min(MAX_ENTRANCE_REVEAL_S, max(0.15, dur * MAX_ENTRANCE_REVEAL_RATIO)), 4)


def choose_ken_burns_preset(scene_id: str, explicit: str | None = None) -> str:
    """Pick a deterministic Ken Burns motion preset for a scene."""
    if explicit and explicit in KEN_BURNS_PRESETS:
        return explicit
    digest = hashlib.sha256((scene_id or "scene").encode("utf-8")).digest()
    return KEN_BURNS_PRESETS[digest[0] % len(KEN_BURNS_PRESETS)]


def ken_burns_eased_progress(progress: float) -> float:
    """Smooth eased curve blended with a linear floor so motion never stalls at the endpoints."""
    p = max(0.0, min(1.0, float(progress)))
    sine_ease = 0.5 - 0.5 * math.cos(math.pi * p)
    return 0.35 * p + 0.65 * sine_ease


def ken_burns_transform(
    progress: float,
    *,
    preset: str = "push_right",
    parallax: bool = False,
) -> dict[str, float]:
    """Compute bounded eased Ken Burns zoom/pan (and optional subtle parallax offset) for `progress in [0, 1]`.

    All translations are strictly bounded by `(scale - 1) * 0.44` so the image always covers 100% of the
    canvas with zero exposed edges.
    """
    e = ken_burns_eased_progress(progress)
    name = preset if preset in KEN_BURNS_PRESETS else "push_right"

    if name == "push_left":
        scale = 1.07 + 0.11 * e
        tx = 0.024 - 0.048 * e
        ty = -0.010 + 0.022 * e
    elif name == "pull_up":
        scale = 1.18 - 0.11 * e
        tx = -0.018 + 0.036 * e
        ty = 0.020 - 0.040 * e
    elif name == "pan_right":
        scale = 1.12 + 0.05 * e
        tx = -0.034 + 0.068 * e
        ty = -0.008 + 0.016 * e
    elif name == "pan_left":
        scale = 1.12 + 0.05 * e
        tx = 0.034 - 0.068 * e
        ty = 0.008 - 0.016 * e
    else:  # push_right (default)
        scale = 1.07 + 0.11 * e
        tx = -0.024 + 0.048 * e
        ty = 0.010 - 0.022 * e

    max_shift = max(0.0, (scale - 1.0) * 0.44)
    tx = max(-max_shift, min(max_shift, tx))
    ty = max(-max_shift, min(max_shift, ty))

    if parallax:
        p_scale = scale + 0.035 + 0.025 * e
        p_max_shift = max(0.0, (p_scale - 1.0) * 0.44)
        p_tx = max(-p_max_shift, min(p_max_shift, tx * 1.45))
        p_ty = max(-p_max_shift, min(p_max_shift, ty * 1.45))
    else:
        p_scale, p_tx, p_ty = scale, tx, ty

    return {
        "scale": round(scale, 5),
        "tx_ratio": round(tx, 5),
        "ty_ratio": round(ty, 5),
        "parallax_scale": round(p_scale, 5),
        "parallax_tx_ratio": round(p_tx, 5),
        "parallax_ty_ratio": round(p_ty, 5),
    }


def can_parallax_split(image_path: Path | None) -> bool:
    """True when a still image has enough resolution and visual contrast to benefit from a subtle parallax split."""
    if image_path is None or not image_path.is_file():
        return False
    try:
        with Image.open(image_path) as im:
            w, h = im.size
            if min(w, h) < 200:
                return False
            gray = im.convert("L").resize((min(w, 96), min(h, 96)))
            lo, hi = gray.getextrema()
            return (hi - lo) >= 24
    except OSError:
        return False


def _crop_cover_ken_burns(
    img: Image.Image,
    *,
    width: int,
    height: int,
    scale: float,
    tx_ratio: float,
    ty_ratio: float,
) -> Image.Image:
    """Resize/crop `img` with cover aspect fit and smooth Ken Burns zoom/pan (zero black border exposure)."""
    src = img.convert("RGB")
    sw, sh = src.size
    if sw <= 0 or sh <= 0:
        return Image.new("RGB", (width, height), "#0B1120")

    target_aspect = width / max(1, height)
    src_aspect = sw / max(1, sh)
    if src_aspect > target_aspect:
        base_h = float(sh)
        base_w = base_h * target_aspect
    else:
        base_w = float(sw)
        base_h = base_w / target_aspect

    eff_scale = max(1.0, float(scale))
    crop_w = max(4.0, base_w / eff_scale)
    crop_h = max(4.0, base_h / eff_scale)

    cx = sw * 0.5 + tx_ratio * base_w
    cy = sh * 0.5 + ty_ratio * base_h
    left = max(0.0, min(sw - crop_w, cx - crop_w * 0.5))
    top = max(0.0, min(sh - crop_h, cy - crop_h * 0.5))
    box = (left, top, left + crop_w, top + crop_h)
    return src.resize((width, height), resample=Image.Resampling.BILINEAR, box=box)


def apply_ken_burns_pillow(
    img: Image.Image,
    *,
    width: int,
    height: int,
    progress: float,
    preset: str = "push_right",
    parallax: bool = False,
) -> Image.Image:
    """Apply eased Ken Burns push/pan (and optional soft-feathered focal parallax layer) in Pillow."""
    xf = ken_burns_transform(progress, preset=preset, parallax=parallax)
    bg = _crop_cover_ken_burns(
        img,
        width=width,
        height=height,
        scale=xf["scale"],
        tx_ratio=xf["tx_ratio"],
        ty_ratio=xf["ty_ratio"],
    )
    if not parallax:
        return bg

    fg = _crop_cover_ken_burns(
        img,
        width=width,
        height=height,
        scale=xf["parallax_scale"],
        tx_ratio=xf["parallax_tx_ratio"],
        ty_ratio=xf["parallax_ty_ratio"],
    )
    # Soft radial focal mask so the foreground depth band drifts gently over the background plane.
    mask = Image.new("L", (width, height), 0)
    mdraw = ImageDraw.Draw(mask)
    rx = int(width * 0.30)
    ry = int(height * 0.30)
    cx, cy = width // 2, int(height * 0.48)
    mdraw.ellipse([(cx - rx, cy - ry), (cx + rx, cy + ry)], fill=170)
    blur_r = max(12, min(width, height) // 12)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=blur_r))
    return Image.composite(fg, bg, mask)


# ---------- Still-scene beat splitting (> ~6 s) ----------


def _extract_callout_payload(
    title: str,
    narration_slice: str,
    *,
    beat_index: int,
    base_data_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a crisp code-drawn callout/data/quote card payload from a split beat's narration slice."""
    text = " ".join((narration_slice or "").split()).strip()
    num_match = re.search(r"\b\d{1,3}(?:,\d{3})+(?:\.\d+)?|\b\d{2,}(?:\.\d+)?%?", text)
    stat_value = num_match.group(0) if num_match else None

    words = text.split()
    if len(words) > 22:
        quote_text = " ".join(words[:22]).rstrip(",;:") + "..."
    else:
        quote_text = text or title

    kicker = "KEY DETAIL" if beat_index == 1 else "CLOSER LOOK"
    if stat_value:
        kicker = "BY THE NUMBERS"

    payload: dict[str, Any] = dict(base_data_spec or {})
    payload.update(
        {
            "callout_kicker": kicker,
            "callout_headline": title[:64],
            "callout_quote": quote_text[:180],
            "callout_stat": stat_value,
        }
    )
    return payload


def _choose_split_boundaries(
    duration_s: float,
    num_beats: int,
    word_timings: list[dict[str, Any]],
    *,
    max_beat_s: float,
) -> list[float]:
    """Compute `[0.0, t1, ..., duration_s]` aligned to word boundaries while keeping every beat <= `max_beat_s`."""
    boundaries: list[float] = [0.0]
    min_beat_s = 1.5
    for idx in range(1, num_beats):
        ideal = duration_s * idx / num_beats
        prev_t = boundaries[-1]
        remaining_beats = num_beats - idx
        lo = max(prev_t + min_beat_s, duration_s - remaining_beats * max_beat_s)
        hi = min(prev_t + max_beat_s, duration_s - remaining_beats * min_beat_s)
        if lo > hi:
            chosen = ideal
        else:
            chosen = max(lo, min(hi, ideal))
            if word_timings:
                candidates = [
                    float(w["start_s"])
                    for w in word_timings
                    if isinstance(w.get("start_s"), (int, float)) and lo <= float(w["start_s"]) <= hi
                ]
                if candidates:
                    chosen = min(candidates, key=lambda t: abs(t - ideal))
        boundaries.append(round(chosen, 3))
    boundaries.append(round(duration_s, 3))
    return boundaries


def split_long_still_scenes(
    scenes: list[StoryboardScene],
    *,
    max_still_s: float = STILL_SPLIT_THRESHOLD_S,
) -> tuple[list[StoryboardScene], list[dict[str, Any]]]:
    """Split any single-still scene longer than `max_still_s` (~6 s) into 2+ visual beats.

    Beat 0 keeps the primary still with eased Ken Burns + parallax.
    Beat 1 switches to a code-drawn callout/data/quote card layered over the still (zero extra image spend).
    Beat 2+ requests a second generated AI image within budget for `ai_illustration` scenes (never for real
    people / `licensed_archive`, which alternate callout cards and contrasting Ken Burns reframing).

    Narration audio (`scene_wavs`) remains continuous; split sub-scenes partition the visual timeline and
    rebased `word_timings` so SRT captions stay exact and video duration equals narration duration.
    """
    expanded: list[StoryboardScene] = []
    split_records: list[dict[str, Any]] = []
    limit = max(2.0, float(max_still_s))

    for scene in scenes:
        dur = float(scene.target_duration_s)
        if scene.kind not in STILL_SCENE_KINDS or dur <= limit:
            # Ensure even short still scenes get a deterministic Ken Burns preset recorded.
            if scene.kind in STILL_SCENE_KINDS:
                scene.data_spec = dict(scene.data_spec or {})
                scene.data_spec.setdefault("motion_preset", choose_ken_burns_preset(scene.scene_id))
                scene.data_spec.setdefault("split_visual_strategy", "ken_burns_still")
            expanded.append(scene)
            continue

        num_beats = max(2, math.ceil(dur / limit))
        boundaries = _choose_split_boundaries(dur, num_beats, scene.word_timings, max_beat_s=limit)
        words_all = (scene.narration_text or "").split()
        sub_scenes: list[StoryboardScene] = []
        base_preset_idx = KEN_BURNS_PRESETS.index(choose_ken_burns_preset(scene.scene_id))

        for b_idx in range(num_beats):
            t0 = boundaries[b_idx]
            t1 = boundaries[b_idx + 1]
            sub_dur = max(1.2, round(t1 - t0, 3))
            suffix = chr(ord("a") + b_idx) if b_idx < 26 else f"_{b_idx + 1}"
            sub_id = f"{scene.scene_id}{suffix}"
            preset = KEN_BURNS_PRESETS[(base_preset_idx + b_idx) % len(KEN_BURNS_PRESETS)]

            # Slice word timings cleanly into [t0, t1) (last beat includes t1) and rebase to 0.0.
            sub_timings: list[dict[str, Any]] = []
            for w in scene.word_timings:
                ws = float(w.get("start_s", 0.0))
                we = float(w.get("end_s", ws + 0.2))
                in_slice = (t0 <= ws < t1) if b_idx < num_beats - 1 else (t0 <= ws <= t1 + 0.05)
                if in_slice:
                    sub_timings.append(
                        {
                            "word": str(w.get("word", "")),
                            "start_s": round(max(0.0, ws - t0), 4),
                            "end_s": round(max(0.05, min(sub_dur, we - t0)), 4),
                        }
                    )
            if sub_timings:
                sub_narration = " ".join(w["word"] for w in sub_timings)
            elif words_all:
                w_lo = int(round(len(words_all) * b_idx / num_beats))
                w_hi = int(round(len(words_all) * (b_idx + 1) / num_beats))
                sub_narration = " ".join(words_all[w_lo : max(w_lo + 1, w_hi)])
            else:
                sub_narration = scene.narration_text

            sub_cues: list[dict[str, Any]] = []
            for cue in scene.cue_anchors:
                cs = float(cue.get("start_s", 0.0))
                if t0 <= cs <= t1:
                    sub_cues.append({"cue_word": cue.get("cue_word", ""), "start_s": round(max(0.0, cs - t0), 4)})

            # Assign visual strategy for each split beat.
            if b_idx == 0:
                strategy = "ken_burns_still"
                needs_new_image = bool(scene.ai_generated and scene.visual_prompt)
                sub_prompt = scene.visual_prompt
            elif b_idx % 2 == 1:
                strategy = "still_callout_card"
                needs_new_image = False
                sub_prompt = scene.visual_prompt
            else:
                if scene.ai_generated and scene.visual_prompt and not scene.depicts_real_person:
                    strategy = "second_generated_image"
                    needs_new_image = True
                    focus_hint = " ".join(sub_narration.split()[:16]).strip()
                    sub_prompt = (
                        f"{scene.visual_prompt}. Alternate framing / closer detail shot illustrating: "
                        f"{focus_hint or scene.title}"
                    )
                else:
                    strategy = "still_callout_card"
                    needs_new_image = False
                    sub_prompt = scene.visual_prompt

            sub_data = dict(scene.data_spec or {})
            sub_data.update(
                {
                    "split_parent_scene_id": scene.scene_id,
                    "split_beat_index": b_idx,
                    "split_beat_count": num_beats,
                    "split_visual_strategy": strategy,
                    "split_needs_new_image": needs_new_image,
                    "split_shared_image_from": None if needs_new_image else f"{scene.scene_id}a",
                    "motion_preset": preset,
                }
            )
            if strategy == "still_callout_card":
                sub_data = _extract_callout_payload(
                    scene.title,
                    sub_narration,
                    beat_index=b_idx,
                    base_data_spec=sub_data,
                )

            sub_scenes.append(
                StoryboardScene(
                    scene_id=sub_id,
                    beat_id=f"{scene.beat_id}{suffix}",
                    act_index=scene.act_index,
                    act_mood=scene.act_mood,
                    kind=scene.kind,
                    title=scene.title,
                    narration_text=sub_narration,
                    target_duration_s=sub_dur,
                    source_line=scene.source_line,
                    ai_generated=scene.ai_generated,
                    ai_badge_text=scene.ai_badge_text,
                    depicts_real_person=scene.depicts_real_person,
                    licensed_media_source=scene.licensed_media_source,
                    visual_prompt=sub_prompt,
                    motion_code=None,
                    motion_template=strategy,
                    data_spec=sub_data,
                    asset_path=scene.asset_path if not needs_new_image else None,
                    audio_path=scene.audio_path if b_idx == 0 else None,
                    word_timings=sub_timings,
                    cue_anchors=sub_cues,
                    revision=scene.revision,
                )
            )

        # Normalize final beat duration so sum matches original duration tightly.
        sum_sub = sum(s.target_duration_s for s in sub_scenes)
        drift = round(dur - sum_sub, 3)
        if abs(drift) > 0.001 and sub_scenes[-1].target_duration_s + drift >= 1.2:
            sub_scenes[-1].target_duration_s = round(sub_scenes[-1].target_duration_s + drift, 3)

        expanded.extend(sub_scenes)
        split_records.append(
            {
                "source_scene_id": scene.scene_id,
                "original_duration_s": round(dur, 3),
                "split_scene_ids": [s.scene_id for s in sub_scenes],
                "split_durations_s": [s.target_duration_s for s in sub_scenes],
                "beat_strategies": [s.data_spec.get("split_visual_strategy") for s in sub_scenes],
            }
        )

    return expanded, split_records


# ---------- Deterministic Pixel Pacing Detectors (Ink Coverage + Static Hold) ----------


def _open_rgb_small(frame: Path | Image.Image, max_w: int, max_h: int) -> tuple[bytes, int, int]:
    if isinstance(frame, Path):
        with Image.open(frame) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w > max_w or h > max_h:
                scale = min(max_w / max(1, w), max_h / max(1, h))
                rgb = rgb.resize((max(16, int(round(w * scale))), max(16, int(round(h * scale)))))
            return rgb.tobytes(), rgb.size[0], rgb.size[1]
    rgb = frame.convert("RGB")
    w, h = rgb.size
    if w > max_w or h > max_h:
        scale = min(max_w / max(1, w), max_h / max(1, h))
        rgb = rgb.resize((max(16, int(round(w * scale))), max(16, int(round(h * scale)))))
    return rgb.tobytes(), rgb.size[0], rgb.size[1]


def measure_frame_ink_coverage(
    frame: Path | Image.Image,
    *,
    exclude_bottom_ratio: float = 0.08,
    exclude_top_right_badge: bool = False,
    rgb_delta_threshold: int = INK_RGB_DELTA_THRESHOLD,
) -> float:
    """Measure foreground "ink coverage" in `[0.0, 1.0]` excluding runtime chrome (Source bar / AI badge).

    Estimates the dominant background RGB via per-channel median across the main content area, then
    computes the fraction of pixels whose Manhattan RGB distance from that background exceeds
    `rgb_delta_threshold`. Blank or mostly-empty frames return `< 0.015`; populated graphics and
    illustrations return `0.03 .. 0.95`.
    """
    raw, w, h = _open_rgb_small(frame, max_w=320, max_h=180)
    crop_h = max(1, int(round(h * (1.0 - max(0.0, min(0.3, exclude_bottom_ratio))))))
    badge_x0 = int(w * 0.68)
    badge_y1 = int(crop_h * 0.14)

    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    step_x = max(1, w // 32)
    step_y = max(1, crop_h // 18)
    for y in range(0, crop_h, step_y):
        row_off = y * w * 3
        in_badge_y = exclude_top_right_badge and y < badge_y1
        for x in range(0, w, step_x):
            if in_badge_y and x >= badge_x0:
                continue
            off = row_off + x * 3
            rs.append(raw[off])
            gs.append(raw[off + 1])
            bs.append(raw[off + 2])
    if not rs:
        return 0.0
    rs.sort()
    gs.sort()
    bs.sort()
    mid = len(rs) // 2
    bg_r, bg_g, bg_b = rs[mid], gs[mid], bs[mid]

    ink_count = 0
    total = 0
    thresh = max(1, int(rgb_delta_threshold))
    for y in range(crop_h):
        row_off = y * w * 3
        in_badge_y = exclude_top_right_badge and y < badge_y1
        for x in range(w):
            if in_badge_y and x >= badge_x0:
                continue
            off = row_off + x * 3
            if abs(raw[off] - bg_r) + abs(raw[off + 1] - bg_g) + abs(raw[off + 2] - bg_b) >= thresh:
                ink_count += 1
            total += 1
    if total <= 0:
        return 0.0
    return round(ink_count / total, 5)


def _compare_rgb_buffers(
    raw_a: bytes,
    raw_b: bytes,
    *,
    pixel_manhattan_threshold: int = STATIC_PIXEL_MANHATTAN_THRESHOLD,
) -> tuple[float, float]:
    n_bytes = min(len(raw_a), len(raw_b))
    n_pixels = n_bytes // 3
    if n_pixels <= 0:
        return 0.0, 0.0
    total_abs = 0
    changed_px = 0
    thresh = max(1, int(pixel_manhattan_threshold))
    for i in range(0, n_pixels * 3, 3):
        dr = abs(raw_a[i] - raw_b[i])
        dg = abs(raw_a[i + 1] - raw_b[i + 1])
        db = abs(raw_a[i + 2] - raw_b[i + 2])
        man = dr + dg + db
        total_abs += man
        if man >= thresh:
            changed_px += 1
    mean_abs_rgb = total_abs / (n_pixels * 3.0)
    changed_ratio = changed_px / n_pixels
    return round(mean_abs_rgb, 4), round(changed_ratio, 5)


def measure_frame_change(frame_a: Path | Image.Image, frame_b: Path | Image.Image) -> tuple[float, float]:
    """Measure `(mean_abs_rgb_diff, changed_pixel_ratio)` between two frames."""
    raw_a, wa, ha = _open_rgb_small(frame_a, max_w=160, max_h=90)
    raw_b, wb, hb = _open_rgb_small(frame_b, max_w=160, max_h=90)
    if (wa, ha) != (wb, hb):
        im_b = Image.open(frame_b).convert("RGB") if isinstance(frame_b, Path) else frame_b.convert("RGB")
        try:
            raw_b = im_b.resize((wa, ha)).tobytes()
        finally:
            if isinstance(frame_b, Path):
                im_b.close()
    return _compare_rgb_buffers(raw_a, raw_b)


def inspect_scene_pacing_frames(
    samples: list[tuple[float, Path | Image.Image]],
    *,
    scene_id: str = "",
    duration_s: float | None = None,
    max_static_hold_s: float = MAX_STATIC_HOLD_S,
    max_empty_after_s: float = MAX_EMPTY_FRAME_S,
    min_ink_coverage: float = MIN_INK_COVERAGE,
    change_threshold: float = STATIC_CHANGE_THRESHOLD,
    changed_pixel_ratio_threshold: float = STATIC_CHANGED_PIXEL_RATIO_THRESHOLD,
    exclude_top_right_badge: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Deterministically measure frame-to-frame motion and ink coverage across timestamped scene frames.

    Flags:
      - `static_hold_exceeded:<hold>s><limit>s` whenever consecutive frames stay visually static > `max_static_hold_s`
      - `near_empty_after_0.8s:t=<t>s:ink=<ink><<min>` whenever any frame at `t >= max_empty_after_s` has
        ink coverage below `min_ink_coverage`.
    """
    ordered = sorted(samples, key=lambda pair: float(pair[0]))
    valid_samples: list[tuple[float, Path | Image.Image]] = []
    for t_s, item in ordered:
        if isinstance(item, Path) and not item.is_file():
            continue
        valid_samples.append((float(t_s), item))

    defects: list[str] = []
    if not valid_samples:
        return defects, {
            "scene_id": scene_id,
            "duration_s": round(float(duration_s or 0.0), 3),
            "sampled_frames_count": 0,
            "longest_static_hold_s": 0.0,
            "mean_frame_change": 0.0,
            "min_ink_coverage_after_0_8s": None,
            "empty_timestamps_after_0_8s": [],
            "max_reveal_s": max_reveal_duration_s(duration_s or 1.5),
            "static_hold_defect": False,
            "near_empty_defect": False,
            "defects": [],
        }

    # 1. Measure ink coverage across sampled frames, especially at t >= max_empty_after_s (0.8 s).
    per_sample_ink: list[tuple[float, float]] = []
    after_threshold_inks: list[tuple[float, float]] = []
    small_buffers: list[tuple[float, bytes, int, int]] = []
    for t_s, item in valid_samples:
        ink = measure_frame_ink_coverage(
            item,
            exclude_top_right_badge=exclude_top_right_badge,
        )
        per_sample_ink.append((round(t_s, 3), ink))
        if t_s >= max_empty_after_s - 1e-6:
            after_threshold_inks.append((round(t_s, 3), ink))
        buf, bw, bh = _open_rgb_small(item, max_w=160, max_h=90)
        small_buffers.append((t_s, buf, bw, bh))

    empty_after = [(t_s, ink) for t_s, ink in after_threshold_inks if ink < min_ink_coverage]
    near_empty_defect = bool(empty_after)
    if empty_after:
        first_t, _ = empty_after[0]
        worst_ink = min(ink for _, ink in empty_after)
        defects.append(f"near_empty_after_0.8s:t={first_t:.2f}s:ink={worst_ink:.4f}<{min_ink_coverage:.3f}")

    # 2. Measure anchor-tracked static hold duration and adjacent frame-to-frame change.
    anchor_t, anchor_buf, anchor_w, anchor_h = small_buffers[0]
    longest_static_s = 0.0
    adj_changes: list[float] = []

    for idx in range(1, len(small_buffers)):
        t_s, cur_buf, cw, ch = small_buffers[idx]
        prev_buf = small_buffers[idx - 1][1]
        if (cw, ch) == (small_buffers[idx - 1][2], small_buffers[idx - 1][3]):
            adj_mean, _ = _compare_rgb_buffers(prev_buf, cur_buf)
            adj_changes.append(adj_mean)

        if (cw, ch) != (anchor_w, anchor_h):
            anchor_t, anchor_buf, anchor_w, anchor_h = t_s, cur_buf, cw, ch
            continue

        mean_diff, changed_ratio = _compare_rgb_buffers(anchor_buf, cur_buf)
        if mean_diff >= change_threshold or changed_ratio >= changed_pixel_ratio_threshold:
            # Visual moved noticeably since anchor_t -> advance anchor.
            anchor_t, anchor_buf = t_s, cur_buf
        else:
            hold_s = max(0.0, t_s - anchor_t)
            if hold_s > longest_static_s:
                longest_static_s = hold_s

    longest_static_s = round(longest_static_s, 3)
    static_hold_defect = longest_static_s > max_static_hold_s
    if static_hold_defect:
        defects.append(f"static_hold_exceeded:{longest_static_s:.2f}s>{max_static_hold_s:.1f}s")

    eff_dur = float(duration_s) if duration_s is not None else max(0.0, valid_samples[-1][0])
    metrics: dict[str, Any] = {
        "scene_id": scene_id,
        "duration_s": round(eff_dur, 3),
        "sampled_frames_count": len(valid_samples),
        "longest_static_hold_s": longest_static_s,
        "mean_frame_change": round(sum(adj_changes) / len(adj_changes), 4) if adj_changes else 0.0,
        "min_ink_coverage_after_0_8s": (
            round(min(ink for _, ink in after_threshold_inks), 5) if after_threshold_inks else None
        ),
        "empty_timestamps_after_0_8s": [t_s for t_s, _ in empty_after],
        "max_reveal_s": max_reveal_duration_s(eff_dur),
        "static_hold_defect": static_hold_defect,
        "near_empty_defect": near_empty_defect,
        "defects": list(defects),
    }
    return defects, metrics


def inspect_clip_pacing(
    mp4_path: Path,
    *,
    scene_id: str = "",
    duration_s: float | None = None,
    sample_interval_s: float = 0.5,
    max_static_hold_s: float = MAX_STATIC_HOLD_S,
    max_empty_after_s: float = MAX_EMPTY_FRAME_S,
    min_ink_coverage: float = MIN_INK_COVERAGE,
    exclude_top_right_badge: bool = False,
    timeout_s: float = 60.0,
) -> tuple[list[str], dict[str, Any]]:
    """Decode sampled frames from a rendered MP4 clip and run deterministic pacing/ink checks."""
    if not mp4_path.is_file():
        return [f"missing_scene_clip:{mp4_path.name}"], {
            "scene_id": scene_id,
            "duration_s": round(float(duration_s or 0.0), 3),
            "sampled_frames_count": 0,
            "longest_static_hold_s": 0.0,
            "mean_frame_change": 0.0,
            "min_ink_coverage_after_0_8s": None,
            "empty_timestamps_after_0_8s": [],
            "static_hold_defect": False,
            "near_empty_defect": False,
            "defects": [f"missing_scene_clip:{mp4_path.name}"],
        }

    step = max(0.2, min(1.0, float(sample_interval_s)))
    sample_fps = 1.0 / step
    with tempfile.TemporaryDirectory(prefix="vs-pacing-probe-") as tmp:
        out_dir = Path(tmp)
        pattern = out_dir / "f_%05d.png"
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(mp4_path),
            "-vf",
            f"fps={sample_fps:.4f},scale=320:-2",
            str(pattern),
        ]
        res = proc.run_bounded(cmd, timeout=timeout_s, cpu_limit=True, text=True)
        extracted = sorted(out_dir.glob("f_*.png"))
        if res.returncode != 0 and not extracted:
            raise RuntimeError(f"Failed to extract clip pacing frames from {mp4_path}: {res.stderr[-300:]}")
        samples: list[tuple[float, Path | Image.Image]] = [(round(idx * step, 3), p) for idx, p in enumerate(extracted)]
        return inspect_scene_pacing_frames(
            samples,
            scene_id=scene_id,
            duration_s=duration_s,
            max_static_hold_s=max_static_hold_s,
            max_empty_after_s=max_empty_after_s,
            min_ink_coverage=min_ink_coverage,
            exclude_top_right_badge=exclude_top_right_badge,
        )


def select_pacing_sample_indices(total_frames: int, fps: int, *, step_s: float = 0.5) -> list[int]:
    """Select deterministic frame indices covering t=0, t≈0.8s, every ~`step_s`, and the final frame."""
    if total_frames <= 0:
        return []
    safe_fps = max(1, int(fps))
    step_frames = max(1, int(round(safe_fps * max(0.2, step_s))))
    indices = set(range(0, total_frames, step_frames))
    indices.add(0)
    indices.add(total_frames - 1)
    # Explicitly sample the first frame at or after 0.8 s (empty-after-0.8s boundary).
    idx_08 = min(total_frames - 1, int(math.ceil(MAX_EMPTY_FRAME_S * safe_fps)))
    indices.add(idx_08)
    # Also sample at max_reveal boundary.
    dur_s = total_frames / float(safe_fps)
    idx_rev = min(total_frames - 1, int(math.ceil(max_reveal_duration_s(dur_s) * safe_fps)))
    indices.add(idx_rev)
    return sorted(indices)


# ---------- Pacing Summary for production_log.json & run_summary.json ----------


@dataclass
class PacingSummary:
    shot_count: int
    total_duration_s: float
    median_shot_length_s: float
    min_shot_length_s: float
    max_shot_length_s: float
    longest_static_hold_s: float
    cuts_per_min: float
    split_scenes_count: int = 0
    max_static_hold_limit_s: float = MAX_STATIC_HOLD_S
    max_empty_frame_limit_s: float = MAX_EMPTY_FRAME_S
    scenes_with_static_hold_defect: list[str] = field(default_factory=list)
    scenes_with_near_empty_defect: list[str] = field(default_factory=list)
    per_scene: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_pacing_summary(
    scenes: list[StoryboardScene],
    scene_pacing_metrics: dict[str, dict[str, Any]] | None = None,
    *,
    split_scenes_count: int = 0,
    total_duration_s: float | None = None,
) -> dict[str, Any]:
    """Compute canonical pacing metrics (`median_shot_length_s`, `longest_static_hold_s`, `cuts_per_min`)."""
    metrics_map = scene_pacing_metrics or {}
    shot_lengths = [max(0.0, float(s.target_duration_s)) for s in scenes]
    sum_shots = sum(shot_lengths)
    eff_total = float(total_duration_s) if (total_duration_s is not None and total_duration_s > 0) else sum_shots

    shot_count = len(scenes)
    median_shot = round(statistics.median(shot_lengths), 3) if shot_lengths else 0.0
    min_shot = round(min(shot_lengths), 3) if shot_lengths else 0.0
    max_shot = round(max(shot_lengths), 3) if shot_lengths else 0.0
    interior_cuts = max(0, shot_count - 1)
    cuts_per_min = round((interior_cuts / (eff_total / 60.0)), 3) if eff_total > 0 else 0.0

    per_scene: list[dict[str, Any]] = []
    longest_static = 0.0
    static_defect_ids: list[str] = []
    empty_defect_ids: list[str] = []

    for s in scenes:
        m = metrics_map.get(s.scene_id) or {}
        hold = round(float(m.get("longest_static_hold_s", 0.0)), 3)
        if hold > longest_static:
            longest_static = hold
        has_static = bool(m.get("static_hold_defect", hold > MAX_STATIC_HOLD_S))
        has_empty = bool(m.get("near_empty_defect", False))
        if has_static:
            static_defect_ids.append(s.scene_id)
        if has_empty:
            empty_defect_ids.append(s.scene_id)
        per_scene.append(
            {
                "scene_id": s.scene_id,
                "kind": s.kind,
                "duration_s": round(float(s.target_duration_s), 3),
                "longest_static_hold_s": hold,
                "min_ink_coverage_after_0_8s": m.get("min_ink_coverage_after_0_8s"),
                "mean_frame_change": m.get("mean_frame_change"),
                "max_reveal_s": m.get("max_reveal_s", max_reveal_duration_s(float(s.target_duration_s))),
                "motion_preset": (s.data_spec or {}).get("motion_preset"),
                "split_visual_strategy": (s.data_spec or {}).get("split_visual_strategy"),
                "static_hold_defect": has_static,
                "near_empty_defect": has_empty,
            }
        )

    return PacingSummary(
        shot_count=shot_count,
        total_duration_s=round(eff_total, 3),
        median_shot_length_s=median_shot,
        min_shot_length_s=min_shot,
        max_shot_length_s=max_shot,
        longest_static_hold_s=round(longest_static, 3),
        cuts_per_min=cuts_per_min,
        split_scenes_count=int(split_scenes_count),
        scenes_with_static_hold_defect=static_defect_ids,
        scenes_with_near_empty_defect=empty_defect_ids,
        per_scene=per_scene,
    ).to_dict()
