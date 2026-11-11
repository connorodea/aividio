"""
Autonomous Self-Healing Editorial, Mid-Roll Cadence, Preset & Brand-Safety Engine (v2.2.0)
Executes silently without halting the pipeline and records every corrective action to
`autonomous_qa_receipts.json`:

1. Near-Miss 8:00 (480s) Mid-Roll Bridge + Open-Loop Cadence Healer (`>= 90s` first slot,
   `125s–165s` cadence, `+/- 45s` sponsor exclusion).
2. Preset, V1 Spine Gap & V3 Overlay Collision Self-Healer: Repairs V1 timeline gaps/overlaps,
   fills missing/invalid/duplicate consecutive GPU Fusion 21.2 presets across all 6 `.setting`
   macros, enforces `>= 3.2s` holds on `quotation_card`/`document_highlight`, and strips V3
   clutter over V2 soundbites (except `lower_third_source_badge`).
3. Quote-Safe YouTube "Green-Icon" Brand-Safety Sanitizer: Rewrites unquoted shock terms in V3
   stamps/titles while strictly preserving verbatim `"..."` evidentiary quotes.
4. Face & Saliency Occlusion Auto-Reframe + Sub-Pixel Phase-Correlation Pan Collision Smoothing.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from fractions import Fraction
import json
import math
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from .cpm_retention_planner import (
    CPMRetentionPlanner,
    EditDecisionPlan,
    MIDROLL_FIRST_SLOT_MIN_SEC,
    MIDROLL_MIN_SPACING_SEC,
    MIDROLL_MIN_VIDEO_SEC,
    ResolveTransformSpec,
    SPONSOR_EXCLUSION_BUFFER_SEC,
    fps_to_fraction,
    frames_to_sec_rational,
    has_open_loop_tension,
)
from .fusion_node_generator import FUSION_PRESET_REGISTRY, normalize_channel_id, normalize_preset_id
from .overlay_choreographer import OverlayChoreographer

BRAND_SAFE_STAMP_MAP: Dict[str, str] = {
    "killed": "TERMINATED",
    "murder": "CRIMINAL FILING",
    "murdered": "CASE RECORD",
    "bloodbath": "MARKET ROUT",
    "execution": "ENFORCEMENT",
    "deadly": "HIGH-RISK",
    "suicide": "CASE EXHIBIT",
    "terror": "SECURITY BRIEF",
    "bomb": "INCIDENT LOG",
    "shoot": "INCIDENT RECORD",
    "shooting": "INCIDENT RECORD",
    "corpse": "FORENSIC RECORD",
    "scam": "DISCREPANCY",
    "ponzi": "LEDGER GAP",
}


def _sanitize_outside_verbatim_quotes(text: str) -> str:
    """Rewrites ad-limiting shock words ONLY outside verbatim `"..."` evidentiary quotes."""
    parts = re.split(r'(["“][^"”]+["”])', text)
    out: List[str] = []
    for idx, seg in enumerate(parts):
        if idx % 2 == 1:
            out.append(seg)
            continue
        updated = seg
        for bad_word, safe_replacement in BRAND_SAFE_STAMP_MAP.items():
            pattern = re.compile(rf"\b{re.escape(bad_word)}\b", flags=re.IGNORECASE)
            if pattern.search(updated):
                updated = pattern.sub(safe_replacement, updated)
        out.append(updated)
    return "".join(out)


@dataclass
class HealingReceipt:
    category: str
    chapter_index: int
    beat_index: int
    clip_id: str
    issue_detected: str
    autonomous_fix: str


class AutonomousSelfHealer:
    """Zero-halt visual, motion, preset, collision, runtime, and ad-suitability self-healing pass."""

    def __init__(self, fps: int = 30, channel_id: str = "power_in_question"):
        self.fps = fps
        self.fps_frac = fps_to_fraction(fps)
        self.channel_id = normalize_channel_id(channel_id)
        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        self.face_cascade = cv2.CascadeClassifier(cascade_path)

    def heal_plan(
        self,
        plan: EditDecisionPlan,
        receipts_out: Optional[Path] = None,
        channel_id: Optional[str] = None,
    ) -> List[HealingReceipt]:
        norm_channel = normalize_channel_id(channel_id or self.channel_id)
        receipts: List[HealingReceipt] = []

        self._heal_near_miss_midroll_runtime(plan, receipts)
        self._heal_preset_and_collision_gaps(plan, receipts, channel_id=norm_channel)
        self._heal_midroll_schedule(plan, receipts)
        self._heal_brand_safety(plan, receipts)
        self._heal_face_occlusions(plan, receipts)
        self._heal_pan_collisions(plan, receipts)

        plan.cpm_diagnostics["autonomous_heals_applied"] = len(receipts)

        if receipts_out is not None:
            receipts_out.parent.mkdir(parents=True, exist_ok=True)
            receipts_out.write_text(
                json.dumps(
                    {
                        "episode_stem": plan.episode_stem,
                        "total_heals_applied": len(receipts),
                        "receipts": [asdict(r) for r in receipts],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        return receipts

    def _heal_near_miss_midroll_runtime(
        self, plan: EditDecisionPlan, receipts: List[HealingReceipt]
    ) -> None:
        fps_frac = fps_to_fraction(plan.fps)
        if plan.total_duration_sec >= MIDROLL_MIN_VIDEO_SEC or plan.total_duration_sec < 462.0:
            return

        chapters = sorted({p.chapter_index for p in plan.placements if p.chapter_index > 1})
        if not chapters:
            return

        orig_dur = plan.total_duration_sec
        deficit_sec = (MIDROLL_MIN_VIDEO_SEC + 1.0) - orig_dur
        per_boundary_sec = deficit_sec / len(chapters)
        if per_boundary_sec > 1.20:
            return

        bridge_frames = max(1, math.ceil(float(Fraction(str(round(per_boundary_sec, 6))) * fps_frac)))

        for idx_c, ch_num in enumerate(chapters):
            shift_f = (idx_c + 1) * bridge_frames
            for pl in plan.placements:
                if pl.chapter_index == ch_num:
                    pl.record_start_frame += shift_f
                    pl.record_end_frame += shift_f

            prev_v1 = [
                p for p in plan.placements
                if p.track_type == "video" and p.track_index == 1 and p.chapter_index == (ch_num - 1)
            ]
            if prev_v1:
                last_v1 = max(prev_v1, key=lambda x: x.record_end_frame)
                last_v1.record_end_frame += bridge_frames
                last_v1.source_end_frame += bridge_frames

        total_added_f = len(chapters) * bridge_frames
        plan.total_frames += total_added_f
        plan.total_duration_sec = round(float(frames_to_sec_rational(plan.total_frames, fps_frac)), 3)
        plan.midroll_eligible = plan.total_duration_sec >= MIDROLL_MIN_VIDEO_SEC
        plan.cpm_diagnostics["midroll_eligible_8min"] = plan.midroll_eligible
        plan.cpm_diagnostics["seconds_to_8min_threshold"] = round(
            max(0.0, MIDROLL_MIN_VIDEO_SEC - plan.total_duration_sec), 2
        )
        plan.cpm_diagnostics["recommendation"] = (
            "8+ minute mid-roll ad inventory UNLOCKED autonomously via scored chapter bridges."
        )

        for pl in plan.placements:
            if pl.role in ("score_bed", "A3_Music_Bed", "room_ambience", "A4_Room_Ambience"):
                pl.record_end_frame = plan.total_frames
                pl.source_end_frame = plan.total_frames

        receipts.append(
            HealingReceipt(
                category="midroll_8min_bridge",
                chapter_index=0,
                beat_index=0,
                clip_id="timeline_master",
                issue_detected=f"Episode was {MIDROLL_MIN_VIDEO_SEC - orig_dur:.2f}s shy of YouTube's 8:00 (480s) mid-roll tier.",
                autonomous_fix=(
                    f"Inserted {float(frames_to_sec_rational(bridge_frames, fps_frac)):.2f}s scored atmospheric chapter bridges across "
                    f"{len(chapters)} transitions -> new runtime {plan.total_duration_sec:.2f}s (mid-rolls UNLOCKED)."
                ),
            )
        )

    def _heal_preset_and_collision_gaps(
        self,
        plan: EditDecisionPlan,
        receipts: List[HealingReceipt],
        channel_id: str = "power_in_question",
    ) -> None:
        fps_frac = fps_to_fraction(plan.fps)

        # 1. Heal V1 spine frame gaps and accidental overlaps
        v1_clips = sorted(
            [p for p in plan.placements if p.track_type == "video" and p.track_index == 1],
            key=lambda x: (x.record_start_frame, x.record_end_frame),
        )
        prev_macro = ""
        for idx, clip in enumerate(v1_clips):
            if idx == 0 and clip.record_start_frame > 0:
                gap_f = clip.record_start_frame
                clip.record_start_frame = 0
                clip.source_end_frame = clip.source_start_frame + max(1, clip.record_end_frame - clip.record_start_frame)
                receipts.append(
                    HealingReceipt(
                        category="timeline_gap_heal",
                        chapter_index=clip.chapter_index,
                        beat_index=clip.beat_index,
                        clip_id=clip.clip_id,
                        issue_detected=f"Leading V1 spine gap of {gap_f} frames at timeline head.",
                        autonomous_fix="Snapped opening V1 clip start to frame 0.",
                    )
                )
            elif idx > 0:
                prev_c = v1_clips[idx - 1]
                delta = clip.record_start_frame - prev_c.record_end_frame
                if delta != 0:
                    prev_c.record_end_frame = clip.record_start_frame
                    if prev_c.record_end_frame <= prev_c.record_start_frame:
                        prev_c.record_end_frame = prev_c.record_start_frame + 1
                        clip.record_start_frame = prev_c.record_end_frame
                    prev_c.source_end_frame = prev_c.source_start_frame + (
                        prev_c.record_end_frame - prev_c.record_start_frame
                    )
                    receipts.append(
                        HealingReceipt(
                            category="timeline_gap_heal",
                            chapter_index=prev_c.chapter_index,
                            beat_index=prev_c.beat_index,
                            clip_id=prev_c.clip_id,
                            issue_detected=f"V1 boundary discontinuity ({delta:+d} frames) before '{clip.clip_id}'.",
                            autonomous_fix=f"Healed V1 cut boundary to exact rational frame {clip.record_start_frame}.",
                        )
                    )

            # 2. Heal missing, invalid, or duplicate back-to-back GPU Fusion presets
            if clip.transform is None:
                clip.transform = ResolveTransformSpec()
            raw_macro = clip.transform.fusion_macro
            is_intentional_split = clip.template_name == "split_screen_5050" and raw_macro is None
            if not is_intentional_split:
                norm_macro = normalize_preset_id(raw_macro or "")
                if norm_macro not in FUSION_PRESET_REGISTRY or (norm_macro == prev_macro and idx > 0):
                    healed_macro = OverlayChoreographer.resolve_clip_fusion_preset(
                        clip, channel_id=channel_id, previous_preset=prev_macro
                    )
                    clip.transform.fusion_macro = healed_macro
                    receipts.append(
                        HealingReceipt(
                            category="preset_heal",
                            chapter_index=clip.chapter_index,
                            beat_index=clip.beat_index,
                            clip_id=clip.clip_id,
                            issue_detected=(
                                f"Missing/invalid GPU Fusion preset '{raw_macro}'."
                                if norm_macro not in FUSION_PRESET_REGISTRY
                                else f"Back-to-back duplicate GPU Fusion preset '{norm_macro}'."
                            ),
                            autonomous_fix=f"Assigned GPU Fusion 21.2 preset '{healed_macro}'.",
                        )
                    )
                    prev_macro = healed_macro
                else:
                    clip.transform.fusion_macro = norm_macro
                    prev_macro = norm_macro

        if v1_clips and plan.total_frames > v1_clips[-1].record_end_frame:
            tail = v1_clips[-1]
            gap_tail = plan.total_frames - tail.record_end_frame
            tail.record_end_frame = plan.total_frames
            tail.source_end_frame = tail.source_start_frame + (tail.record_end_frame - tail.record_start_frame)
            receipts.append(
                HealingReceipt(
                    category="timeline_gap_heal",
                    chapter_index=tail.chapter_index,
                    beat_index=tail.beat_index,
                    clip_id=tail.clip_id,
                    issue_detected=f"Trailing V1 gap of {gap_tail} frames before timeline end.",
                    autonomous_fix=f"Extended tail V1 clip to frame {plan.total_frames}.",
                )
            )

        # 3. Enforce V3 >= 3.2s evidence holds, V2 soundbite anti-clutter, and V3 collision resolution
        choreo_stats = OverlayChoreographer.enforce_choreography_rules(plan, channel_id=channel_id)
        total_choreo_fixes = (
            choreo_stats["holds_extended"]
            + choreo_stats["clutter_blocked"]
            + choreo_stats["v3_collisions_resolved"]
        )
        if total_choreo_fixes > 0:
            receipts.append(
                HealingReceipt(
                    category="overlay_collision_heal",
                    chapter_index=0,
                    beat_index=0,
                    clip_id="v3_overlay_bus",
                    issue_detected=(
                        f"Detected V3 overlay issues (short_holds={choreo_stats['holds_extended']}, "
                        f"soundbite_clutter={choreo_stats['clutter_blocked']}, "
                        f"v3_overlaps={choreo_stats['v3_collisions_resolved']})."
                    ),
                    autonomous_fix=(
                        "Enforced >= 3.2s quotation/document holds, stripped non-badge V3 clutter over V2 soundbites, "
                        "and resolved V3 track collisions."
                    ),
                )
            )
        plan.total_duration_sec = round(float(frames_to_sec_rational(plan.total_frames, fps_frac)), 3)

    def _heal_midroll_schedule(self, plan: EditDecisionPlan, receipts: List[HealingReceipt]) -> None:
        fps_frac = fps_to_fraction(plan.fps)
        total_sec = float(frames_to_sec_rational(plan.total_frames, fps_frac))

        if total_sec < MIDROLL_MIN_VIDEO_SEC:
            if plan.midroll_slots:
                plan.midroll_slots = []
                plan.cpm_diagnostics["planned_midroll_count"] = 0
                receipts.append(
                    HealingReceipt(
                        category="midroll_schedule_heal",
                        chapter_index=0,
                        beat_index=0,
                        clip_id="midroll_planner",
                        issue_detected=f"Mid-roll slots present on sub-8:00 timeline ({total_sec:.2f}s).",
                        autonomous_fix="Cleared mid-roll slots for < 480.0s compliance.",
                    )
                )
            return

        sponsor_zones: List[Tuple[float, float]] = []
        for pl in plan.placements:
            if pl.role == "sponsor_narration" or pl.template_name in ("sponsor_lower_third", "sponsor_disclosure_card"):
                st_s = float(frames_to_sec_rational(pl.record_start_frame, fps_frac))
                en_s = float(frames_to_sec_rational(pl.record_end_frame, fps_frac))
                sponsor_zones.append(
                    (max(0.0, st_s - SPONSOR_EXCLUSION_BUFFER_SEC), min(total_sec, en_s + SPONSOR_EXCLUSION_BUFFER_SEC))
                )

        slots = list(plan.midroll_slots)
        needs_replan = len(slots) == 0
        violation_reason = "8:00+ timeline had 0 scheduled mid-roll slots."

        for idx, sl in enumerate(slots):
            if sl.timeline_sec < MIDROLL_FIRST_SLOT_MIN_SEC - 0.05:
                needs_replan = True
                violation_reason = f"First mid-roll at {sl.timeline_sec:.1f}s violated >= 90s minimum."
                break
            if idx > 0 and (sl.timeline_sec - slots[idx - 1].timeline_sec) < (MIDROLL_MIN_SPACING_SEC - 0.5):
                needs_replan = True
                violation_reason = (
                    f"Mid-roll spacing {sl.timeline_sec - slots[idx - 1].timeline_sec:.1f}s violated >= 125s cadence."
                )
                break
            if any(z0 <= sl.timeline_sec <= z1 for z0, z1 in sponsor_zones):
                needs_replan = True
                violation_reason = f"Mid-roll at {sl.timeline_sec:.1f}s collided with +/-45s sponsor exclusion zone."
                break

        if needs_replan:
            rebuilt = CPMRetentionPlanner.replan_midrolls_for_plan(plan)
            plan.midroll_slots = rebuilt
            plan.cpm_diagnostics["planned_midroll_count"] = len(rebuilt)
            plan.cpm_diagnostics["open_loop_midroll_count"] = sum(
                1 for s in rebuilt if has_open_loop_tension(s.open_loop_prompt) or "Open-loop" in s.reason
            )
            if rebuilt:
                receipts.append(
                    HealingReceipt(
                        category="midroll_schedule_heal",
                        chapter_index=0,
                        beat_index=0,
                        clip_id="midroll_planner",
                        issue_detected=violation_reason,
                        autonomous_fix=(
                            f"Rebuilt {len(rebuilt)} open-loop mid-roll slots (>= 90s first, 125s-165s cadence, +/-45s sponsor safe)."
                        ),
                    )
                )

    def _heal_brand_safety(self, plan: EditDecisionPlan, receipts: List[HealingReceipt]) -> None:
        fps_frac = fps_to_fraction(plan.fps)
        first_15s_f = int(round(Fraction(15, 1) * fps_frac))
        v3_items = [p for p in plan.placements if p.track_type == "video" and p.track_index == 3]
        for item in v3_items:
            payload = item.template_payload
            if not payload:
                continue
            in_first_15s = item.record_start_frame < first_15s_f
            for key in ("stamp", "kicker", "tag", "highlight_gold", "title", "headline"):
                val = payload.get(key)
                if not isinstance(val, str) or not val:
                    continue
                updated = _sanitize_outside_verbatim_quotes(val)
                if updated != val:
                    payload[key] = updated
                    receipts.append(
                        HealingReceipt(
                            category="brand_safety",
                            chapter_index=item.chapter_index,
                            beat_index=item.beat_index,
                            clip_id=item.clip_id,
                            issue_detected=(
                                f"Ad-limiting trigger in V3 '{key}' ({'FIRST 15s ' if in_first_15s else ''}text: '{val}')."
                            ),
                            autonomous_fix=f"Sanitized unquoted on-screen text to institutional phrasing: '{updated}'.",
                        )
                    )

    def _heal_face_occlusions(self, plan: EditDecisionPlan, receipts: List[HealingReceipt]) -> None:
        v1_by_start = {
            (p.chapter_index, p.beat_index): p
            for p in plan.placements
            if p.track_type == "video" and p.track_index == 1
        }
        v3_items = [p for p in plan.placements if p.track_type == "video" and p.track_index == 3]

        for v3 in v3_items:
            if v3.template_name not in ("lower_left_sweep", "lower_third_source_badge", "chapter_banner"):
                continue
            v1 = v1_by_start.get((v3.chapter_index, v3.beat_index))
            if not v1 or not v1.media_path or not Path(v1.media_path).exists():
                continue

            frame = self._read_sample_frame(Path(v1.media_path), v1.source_start_frame + 10)
            if frame is None:
                continue

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = self.face_cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(50, 50))
            if len(faces) == 0:
                continue

            fh_img, fw_img = gray.shape[:2]
            sx, sy = 1920.0 / max(1, fw_img), 1080.0 / max(1, fh_img)

            for (fx, fy, fw, fh) in faces:
                cx = (fx + fw / 2.0) * sx
                cy = (fy + fh / 2.0) * sy

                if v3.template_name in ("lower_left_sweep", "lower_third_source_badge") and (60 <= cx <= 1260) and (740 <= cy <= 1040):
                    if cx < 900:
                        v3.template_payload["align_right"] = True
                        fix_msg = "Mirrored lower-third box to right margin (right: 72px) to clear subject face."
                    else:
                        if v1.transform:
                            v1.transform.zoom_x = max(v1.transform.zoom_x, 1.12)
                            v1.transform.zoom_y = max(v1.transform.zoom_y, 1.12)
                            v1.transform.tilt = 68.0
                        fix_msg = "Reframed V1 (Zoom=1.12, Tilt=+68px) to lift subject above lower-third."
                    receipts.append(
                        HealingReceipt(
                            category="occlusion_reframe",
                            chapter_index=v3.chapter_index,
                            beat_index=v3.beat_index,
                            clip_id=v1.clip_id,
                            issue_detected=f"Detected face at ({cx:.0f}, {cy:.0f}) inside lower-left overlay zone.",
                            autonomous_fix=fix_msg,
                        )
                    )
                    break

                if v3.template_name == "chapter_banner" and (240 <= cx <= 1680) and (40 <= cy <= 250):
                    if v1.transform:
                        v1.transform.zoom_x = max(v1.transform.zoom_x, 1.12)
                        v1.transform.zoom_y = max(v1.transform.zoom_y, 1.12)
                        v1.transform.tilt = -64.0
                    receipts.append(
                        HealingReceipt(
                            category="occlusion_reframe",
                            chapter_index=v3.chapter_index,
                            beat_index=v3.beat_index,
                            clip_id=v1.clip_id,
                            issue_detected=f"Detected face at ({cx:.0f}, {cy:.0f}) colliding with top chapter banner.",
                            autonomous_fix="Reframed V1 (Zoom=1.12, Tilt=-64px) to clear top banner safe zone.",
                        )
                    )
                    break

    def _heal_pan_collisions(self, plan: EditDecisionPlan, receipts: List[HealingReceipt]) -> None:
        v1_clips = sorted(
            [p for p in plan.placements if p.track_type == "video" and p.track_index == 1],
            key=lambda x: x.record_start_frame,
        )
        flow_cache: Dict[tuple[str, int], float] = {}
        prev_dx = 0.0
        for idx, clip in enumerate(v1_clips):
            if not clip.media_path or not Path(clip.media_path).exists():
                prev_dx = 0.0
                continue
            cache_key = (clip.media_path, clip.source_start_frame)
            if cache_key not in flow_cache:
                flow_cache[cache_key] = self._estimate_horizontal_flow(Path(clip.media_path), clip.source_start_frame)
            dx = flow_cache[cache_key]
            # Opposing global camera pans > 2.5 px/frame each on a 1920px timeline
            if idx > 0 and (prev_dx * dx < -6.25):
                if clip.transform:
                    prev_macro = v1_clips[idx - 1].transform.fusion_macro if v1_clips[idx - 1].transform else ""
                    target_macro = (
                        "gpu_impact_punch" if prev_macro == "gpu_subtle_push_in" else "gpu_subtle_push_in"
                    )
                    clip.transform.fusion_macro = target_macro
                    receipts.append(
                        HealingReceipt(
                            category="pan_continuity",
                            chapter_index=clip.chapter_index,
                            beat_index=clip.beat_index,
                            clip_id=clip.clip_id,
                            issue_detected=f"Opposing global camera pan (prev dx={prev_dx:.1f}px/f, curr dx={dx:.1f}px/f).",
                            autonomous_fix=f"Switched V1 Fusion spline to forward z-axis '{target_macro}' to cushion cut momentum.",
                        )
                    )
            prev_dx = dx

    @staticmethod
    def _read_sample_frame(video_path: Path, frame_idx: int) -> Optional[np.ndarray]:
        cap = cv2.VideoCapture(str(video_path))
        try:
            if not cap.isOpened():
                return None
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, frame_idx))
            ok, frame = cap.read()
            return frame if ok else None
        finally:
            cap.release()

    @staticmethod
    def _estimate_horizontal_flow(video_path: Path, start_frame: int) -> float:
        """
        Measures global camera horizontal pan velocity in 1920px timeline pixels/frame
        via sub-pixel 2D Fourier phase correlation (`cv2.phaseCorrelate`).
        """
        cap = cv2.VideoCapture(str(video_path))
        try:
            if not cap.isOpened():
                return 0.0
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, start_frame + 2))
            ok1, f1 = cap.read()
            ok2, f2 = cap.read()
        finally:
            cap.release()
        if not (ok1 and ok2 and f1 is not None and f2 is not None):
            return 0.0
        g1 = cv2.resize(cv2.cvtColor(f1, cv2.COLOR_BGR2GRAY), (320, 180)).astype(np.float32)
        g2 = cv2.resize(cv2.cvtColor(f2, cv2.COLOR_BGR2GRAY), (320, 180)).astype(np.float32)
        win = cv2.createHanningWindow((320, 180), cv2.CV_32F)
        (dx, _dy), response = cv2.phaseCorrelate(g1, g2, win)
        if response < 0.08:
            return 0.0
        return float(dx * 6.0)
