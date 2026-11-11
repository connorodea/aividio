"""
Canonical Semantic Timeline & Edit Plan Builder (`studio_core/canonical_planner.py`, v2.2.0)

Generates ONE `CanonicalEditPlan` consumed by both DaVinci Resolve (API / FCPXML 1.10)
and the FFmpeg canonical renderer:
- Semantic beats (`explain_claim`, `establish_place_time`, `show_evidence`,
  `clarify_relationship`, `carry_emotion`, `intentional_pause`) — no equal-length slicing,
  no modulo clip cycling, no mandatory zoom, no hardcoded `0:28` gimmick.
- Word-exact `trigger_terms` V3 graphic frame snapping using per-segment `faster-whisper` word timestamps.
- Atomic soundbite integration updating canonical video (`V2`), `A2_interviews` (with J/L cuts),
  narration offsets, caption offsets, chapter markers (`[Sponsor]` prefixed when `is_sponsor=True`),
  graphics, `-4.0 dB` deeper sponsor ducking keyframes, and `8:00+` (`480s`) mid-roll ad-break markers together.
"""
from __future__ import annotations

from fractions import Fraction
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple

from .audio_post import AudioMixReceipt, AudioPostEngine
from .cpm_engine import HighCPMMonetizationEngine
from .schemas import (
    AssetRecord,
    CanonicalEditPlan,
    CaptionCue,
    ChannelProfile,
    ChapterMarker,
    EditDecision,
    EpisodeSpec,
    PLAN_SCHEMA_VERSION,
    ShotDecision,
    TransformSpec,
    validate_episode_spec,
)
from .timecode import RationalFrameRate


VALID_GPU_CAMERA_PRESETS = frozenset(
    {
        "gpu_subtle_push_in",
        "gpu_subtle_pull_out",
        "gpu_impact_punch",
        "gpu_document_rostrum_drift",
        "gpu_parallax_pan_right",
        "gpu_six_insider_hud_focus",
    }
)

_PRESET_TAG_RE = re.compile(r"\[(gpu_[a-z0-9_]+)\]")


def select_gpu_camera_preset(
    *,
    shot_index: int,
    chapter_index: int,
    channel_id: str,
    asset_kind: str,
    color_characteristics: str,
    intentional_still_hold: bool = False,
    component_type: str = "",
    beat_purpose: str = "explain_claim",
    is_soundbite: bool = False,
    prev_preset: str = "",
    push_toggle: bool = True,
    explicit_hint: str = "",
) -> Tuple[str, bool]:
    """
    Deterministically selects a non-repeating GPU Fusion camera preset so consecutive cuts
    never share static framing while honoring channel & exhibit semantics.
    Returns `(preset_name, next_push_toggle)`.
    """
    if explicit_hint in VALID_GPU_CAMERA_PRESETS and explicit_hint != prev_preset:
        next_toggle = (not push_toggle) if explicit_hint in ("gpu_subtle_push_in", "gpu_subtle_pull_out") else push_toggle
        return explicit_hint, next_toggle

    if is_soundbite or (shot_index == 1 and chapter_index == 1 and not intentional_still_hold and asset_kind == "video"):
        cand = "gpu_impact_punch" if prev_preset != "gpu_impact_punch" else "gpu_subtle_push_in"
        return cand, False

    if intentional_still_hold or asset_kind == "image" or color_characteristics == "document_scan":
        if prev_preset != "gpu_document_rostrum_drift":
            return "gpu_document_rostrum_drift", push_toggle
        fallback = "gpu_six_insider_hud_focus" if channel_id == "six_insider" else "gpu_subtle_pull_out"
        return fallback, push_toggle

    if channel_id == "six_insider" or color_characteristics == "game_hud_rgb":
        hud_comp = component_type in ("gaming_zoom_loupe", "gaming_screenshot_annotation")
        wants_hud = hud_comp or (beat_purpose == "show_evidence" and prev_preset != "gpu_six_insider_hud_focus")
        if wants_hud and prev_preset != "gpu_six_insider_hud_focus":
            return "gpu_six_insider_hud_focus", push_toggle
        if prev_preset not in ("gpu_six_insider_hud_focus", "gpu_impact_punch") and (shot_index % 3 == 2):
            return "gpu_six_insider_hud_focus", push_toggle

    cand = "gpu_subtle_push_in" if push_toggle else "gpu_subtle_pull_out"
    if cand == prev_preset:
        cand = "gpu_subtle_pull_out" if cand == "gpu_subtle_push_in" else "gpu_subtle_push_in"
    next_toggle = cand != "gpu_subtle_push_in"
    return cand, next_toggle


class CanonicalTimelinePlanner:
    @staticmethod
    def _snap_v1_intervals_to_clause_boundaries(
        v1_intervals: List[Tuple[int, int]],
        shots: List[ShotDecision],
        asset_map: Dict[str, AssetRecord],
        words_list: List[Dict[str, Any]],
        rate: RationalFrameRate,
        min_clip_hold_sec: float,
        max_window_sec: Fraction = Fraction(9, 20),
        min_breath_gap_sec: Fraction = Fraction(3, 25),
    ) -> List[Tuple[int, int]]:
        """
        Snaps internal chapter V1 cut boundaries (`v1_intervals`) to the nearest spoken
        clause/breath pause (`.,;—?!` or inter-word gap `>= 120ms` within `+/- 0.45s`) using
        exact `Fraction` rational frame math while preserving `min_clip_hold_sec`, exact
        per-segment frame totals, asset duration bounds, and zero mid-syllable cuts.
        """
        if not words_list or len(v1_intervals) < 2 or len(v1_intervals) != len(shots):
            return v1_intervals

        parsed_words: List[Tuple[Fraction, Fraction, str]] = []
        for w in words_list:
            try:
                st_s = Fraction(str(round(float(w.get("start_sec", -1.0)), 6)))
                en_s = Fraction(str(round(float(w.get("end_sec", -1.0)), 6)))
                tok = str(w.get("word", "")).strip()
                if st_s >= 0 and en_s >= st_s and tok:
                    parsed_words.append((st_s, en_s, tok))
            except Exception:
                continue

        if not parsed_words:
            return v1_intervals

        parsed_words.sort(key=lambda item: (item[0], item[1]))

        # Precompute inter-word boundary anchors: (w_end, next_start, anchor_sec, tier, gap_sec)
        anchors: List[Tuple[Fraction, Fraction, Fraction, int, Fraction]] = []
        for i, (_, w_en, tok) in enumerate(parsed_words):
            nxt_st = parsed_words[i + 1][0] if (i + 1) < len(parsed_words) else w_en
            gap = max(Fraction(0, 1), nxt_st - w_en)
            anchor_sec = w_en + (gap / 2)
            cleaned = tok.rstrip("\"'’”)]}")
            strong_p = cleaned.endswith((".", "?", "!", "—", "–", ";", ":"))
            comma_p = cleaned.endswith(",")
            breath_p = gap >= min_breath_gap_sec
            if strong_p and breath_p:
                tier = 3
            elif strong_p or (comma_p and breath_p):
                tier = 2
            elif comma_p or breath_p:
                tier = 1
            else:
                tier = 0
            anchors.append((w_en, nxt_st, anchor_sec, tier, gap))

        margin_syllable = Fraction(1, 120)

        def _chops_mid_word(sec_val: Fraction) -> bool:
            for w_st, w_en, _ in parsed_words:
                if w_st > sec_val:
                    break
                if (w_st + margin_syllable) < sec_val < (w_en - margin_syllable):
                    return True
            return False

        snapped = list(v1_intervals)
        min_hold_f = max(1, rate.sec_to_frames(Fraction(str(min_clip_hold_sec))))

        for b in range(1, len(snapped)):
            sh_l = shots[b - 1]
            sh_r = shots[b]
            # Strictly preserve outer chapter/segment boundaries & exact per-segment frame totals
            if sh_l.chapter_index != sh_r.chapter_index or sh_l.segment_id != sh_r.segment_id:
                continue

            st_l, cut_f = snapped[b - 1]
            _, en_r = snapped[b]
            req_min_l = min(min_hold_f, cut_f - st_l)
            req_min_r = min(min_hold_f, en_r - cut_f)
            low_f = st_l + max(1, req_min_l)
            high_f = en_r - max(1, req_min_r)

            # Respect source video asset frame caps so slower-speech tail clamping never overflows
            asset_l = asset_map.get(sh_l.asset_id)
            if asset_l and asset_l.kind == "video" and asset_l.duration_sec > 0:
                max_l_f = max(cut_f - st_l, rate.sec_to_frames(Fraction(str(asset_l.duration_sec))))
                high_f = min(high_f, st_l + max_l_f)
            asset_r = asset_map.get(sh_r.asset_id)
            if asset_r and asset_r.kind == "video" and asset_r.duration_sec > 0:
                max_r_f = max(en_r - cut_f, rate.sec_to_frames(Fraction(str(asset_r.duration_sec))))
                low_f = max(low_f, en_r - max_r_f)

            if low_f > high_f:
                continue

            cut_sec = rate.frames_to_exact_sec(cut_f)
            win_low_sec = max(Fraction(0, 1), cut_sec - max_window_sec)
            win_high_sec = cut_sec + max_window_sec

            clause_candidates: List[Tuple[Fraction, int, Fraction, int]] = []
            word_gap_candidates: List[Tuple[int, int]] = []

            for w_en, nxt_st, anchor_sec, tier, gap in anchors:
                if anchor_sec < win_low_sec:
                    continue
                if anchor_sec > win_high_sec:
                    break

                raw_f = rate.sec_to_frames(anchor_sec)
                chosen_f: Optional[int] = None
                for cand_f in (raw_f, raw_f + 1, raw_f - 1):
                    if not (low_f <= cand_f <= high_f):
                        continue
                    f_sec = rate.frames_to_exact_sec(cand_f)
                    if abs(f_sec - cut_sec) > max_window_sec:
                        continue
                    if not _chops_mid_word(f_sec):
                        chosen_f = cand_f
                        break
                if chosen_f is None:
                    continue

                dist_f = abs(chosen_f - cut_f)
                if tier >= 1:
                    # Rank by punctuation/breath quality minus modest distance penalty so nearby strong pauses win
                    score = Fraction(tier * 100, 1) - Fraction(dist_f * 3, 1) + min(Fraction(25, 1), gap * 40)
                    clause_candidates.append((score, tier, -Fraction(dist_f, 1), chosen_f))
                else:
                    word_gap_candidates.append((-dist_f, chosen_f))

            best_f = cut_f
            if clause_candidates:
                clause_candidates.sort(reverse=True)
                best_f = clause_candidates[0][3]
            elif _chops_mid_word(cut_sec) and word_gap_candidates:
                word_gap_candidates.sort(reverse=True)
                best_f = word_gap_candidates[0][1]

            if best_f != cut_f and low_f <= best_f <= high_f:
                snapped[b - 1] = (st_l, best_f)
                snapped[b] = (best_f, en_r)

        return snapped
    @classmethod
    def build_canonical_plan(
        cls,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        mix_receipt: AudioMixReceipt,
        captions: List[CaptionCue],
        graphic_pngs: Dict[str, Path],
    ) -> CanonicalEditPlan:
        validation_errors = validate_episode_spec(spec, profile)
        if validation_errors:
            raise ValueError("EpisodeSpec validation failed:\n- " + "\n- ".join(validation_errors))

        rate = profile.rate
        total_frames = max(1, len(spec.shot_decisions), rate.sec_to_frames(Fraction(mix_receipt.total_samples, profile.audio["sample_rate"])))
        asset_map: Dict[str, AssetRecord] = {a.asset_id: a for a in spec.assets}

        # Load word-level timestamps if available for spoken-trigger graphic snapping
        words_list: List[Dict[str, Any]] = []
        if mix_receipt.word_timestamps_path and Path(mix_receipt.word_timestamps_path).exists():
            try:
                words_list = json.loads(Path(mix_receipt.word_timestamps_path).read_text(encoding="utf-8"))
            except Exception:
                words_list = []

        # Scale shot durations proportionally using exact rational Fraction math if total actual audio duration
        # (including inserted soundbites) differs from initial estimated shot sum, preserving exact frame sum == total_frames!
        planned_shot_durs = [max(Fraction(1, 2), Fraction(str(sh.duration_sec))) for sh in spec.shot_decisions]
        sum_planned = sum(planned_shot_durs, Fraction(0, 1)) or Fraction(1, 1)
        exact_total_sec = rate.frames_to_exact_sec(total_frames)
        scaled_durs = [(d * exact_total_sec) / sum_planned for d in planned_shot_durs]
        if scaled_durs:
            rem_sec = exact_total_sec - sum(scaled_durs[:-1], Fraction(0, 1))
            scaled_durs[-1] = max(Fraction(1, int(rate.float_fps) or 30), rem_sec)

        v1_intervals = rate.allocate_contiguous_frames(scaled_durs, origin_frame=0)
        if v1_intervals:
            n_v1 = len(v1_intervals)
            # Walk backward to guarantee every V1 interval has strictly positive duration (>= 1 frame) and ends at total_frames
            cur_end = total_frames
            for k in range(n_v1 - 1, -1, -1):
                st_k, _ = v1_intervals[k]
                max_valid_st = max(k, cur_end - 1)
                new_st = min(st_k, max_valid_st) if k > 0 else 0
                v1_intervals[k] = (new_st, cur_end)
                cur_end = new_st

            if words_list:
                min_hold_sec = float(profile.video.get("min_clip_duration_sec", 2.0))
                v1_intervals = cls._snap_v1_intervals_to_clause_boundaries(
                    v1_intervals=v1_intervals,
                    shots=spec.shot_decisions,
                    asset_map=asset_map,
                    words_list=words_list,
                    rate=rate,
                    min_clip_hold_sec=min_hold_sec,
                )

        decisions: List[EditDecision] = []
        prev_v1_preset = ""
        push_toggle = True

        # 1. Track V1: Semantic Primary Shots + Track V3: Profile-Driven Graphic Plates
        for idx, (shot, (st_f, en_f)) in enumerate(zip(spec.shot_decisions, v1_intervals), start=1):
            dur_f = max(1, en_f - st_f)
            asset = asset_map[shot.asset_id]
            src_in_f = rate.sec_to_frames(shot.source_in_sec)
            if asset.kind == "video":
                avail_out_f = rate.sec_to_frames(shot.source_out_sec)
                if avail_out_f - src_in_f < dur_f:
                    max_asset_f = rate.sec_to_frames(asset.duration_sec) if asset.duration_sec > 0 else (src_in_f + dur_f)
                    if src_in_f + dur_f <= max_asset_f:
                        src_out_f = src_in_f + dur_f
                    elif dur_f <= max_asset_f:
                        src_in_f = max(0, max_asset_f - dur_f)
                        src_out_f = max_asset_f
                    else:
                        raise ValueError(
                            f"Shot '{shot.shot_id}' requires {dur_f} frames from '{asset.asset_id}' "
                            f"starting at {src_in_f}, exceeding asset length {max_asset_f}."
                        )
                else:
                    src_out_f = src_in_f + dur_f
            else:
                src_in_f, src_out_f = 0, dur_f

            hint_m = _PRESET_TAG_RE.search(shot.duration_rationale or "")
            explicit_hint = hint_m.group(1) if hint_m else ""
            comp_type = shot.graphic.component_type if shot.graphic is not None else ""
            is_sb_shot = abs(shot.j_l_audio_bridge_sec) > 1e-6 or ("soundbite" in (shot.duration_rationale or "").lower())
            gpu_preset, push_toggle = select_gpu_camera_preset(
                shot_index=idx,
                chapter_index=shot.chapter_index,
                channel_id=profile.channel_id,
                asset_kind=asset.kind,
                color_characteristics=asset.color_characteristics,
                intentional_still_hold=shot.intentional_still_hold,
                component_type=comp_type,
                beat_purpose=shot.beat_purpose,
                is_soundbite=is_sb_shot,
                prev_preset=prev_v1_preset,
                push_toggle=push_toggle,
                explicit_hint=explicit_hint,
            )
            prev_v1_preset = gpu_preset

            if shot.intentional_still_hold or asset.kind == "image" or asset.color_characteristics in ("document_scan", "game_hud_rgb"):
                motion_style = "none"
            else:
                motion_style = "restrained_push" if gpu_preset in ("gpu_subtle_push_in", "gpu_impact_punch") else "restrained_pull"

            decisions.append(
                EditDecision(
                    decision_id=f"v1_{shot.shot_id}",
                    timeline_start_frame=st_f,
                    timeline_end_frame=en_f,
                    source_in_frame=src_in_f,
                    source_out_frame=src_out_f,
                    track_type="video",
                    track_index=1,
                    role="primary_footage",
                    chapter_index=shot.chapter_index,
                    asset_id=shot.asset_id,
                    media_path=asset.original_path,
                    claim_id=shot.claim_id,
                    source_id=shot.source_id,
                    beat_purpose=shot.beat_purpose,
                    duration_rationale=shot.duration_rationale,
                    transform=TransformSpec(motion_style=motion_style, fusion_macro=gpu_preset),
                    fade_in_frames=6 if shot.transition_in == "dissolve" else 0,
                    j_l_offset_frames=rate.sec_to_frames(shot.j_l_audio_bridge_sec),
                    intentional_still_hold=shot.intentional_still_hold,
                    intentional_silence=shot.intentional_silence,
                )
            )

            if shot.graphic is not None:
                png_p = graphic_pngs.get(shot.graphic.graphic_id)
                if png_p is None or not png_p.exists():
                    raise FileNotFoundError(f"Missing rendered graphic plate for '{shot.graphic.graphic_id}'")
                ent_f = int(profile.design_tokens.get("entrance_frames", 8))
                ext_f = int(profile.design_tokens.get("exit_frames", 6))
                g_st = st_f + min(4, dur_f // 8)
                g_en = en_f - min(4, dur_f // 8)

                # Snap V3 graphic start frame to exact spoken trigger word if inside shot window
                if shot.graphic.trigger_terms and words_list:
                    shot_st_sec = rate.frames_to_sec(st_f)
                    shot_en_sec = rate.frames_to_sec(en_f)
                    shot_words = [
                        w for w in words_list
                        if shot_st_sec - 0.15 <= float(w.get("start_sec", -1.0)) <= shot_en_sec
                    ]
                    if shot_words:
                        trig_sec = AudioPostEngine.find_spoken_trigger_sec(
                            shot_words, shot.graphic.trigger_terms, default_sec=-1.0
                        )
                        if trig_sec >= 0.0:
                            trig_f = rate.sec_to_frames(trig_sec)
                            if st_f <= trig_f < en_f - (ent_f + ext_f + 6):
                                g_st = trig_f

                if g_en <= g_st + ent_f + ext_f:
                    g_st, g_en = st_f, en_f
                decisions.append(
                    EditDecision(
                        decision_id=f"v3_{shot.graphic.graphic_id}",
                        timeline_start_frame=g_st,
                        timeline_end_frame=g_en,
                        source_in_frame=0,
                        source_out_frame=g_en - g_st,
                        track_type="video",
                        track_index=3,
                        role="graphic_overlay",
                        chapter_index=shot.chapter_index,
                        asset_id=shot.graphic.graphic_id,
                        media_path=str(png_p),
                        claim_id=shot.claim_id,
                        source_id=shot.source_id,
                        beat_purpose=shot.beat_purpose,
                        duration_rationale="Entrance + readable hold + exit graphic overlay",
                        graphic_spec=shot.graphic,
                        fade_in_frames=ent_f,
                        fade_out_frames=ext_f,
                        intentional_still_hold=True,
                    )
                )

        # 2. Track V2: Authentic Interview / Soundbite Cutaways with J/L Cut Bridges
        for sb_w in mix_receipt.soundbite_windows:
            vid_aid = str(sb_w["video_asset_id"])
            if vid_aid not in asset_map:
                continue
            v_asset = asset_map[vid_aid]
            aud_st_s = float(sb_w["timeline_start_sec"])
            aud_en_s = float(sb_w["timeline_end_sec"])
            j_lead_s = float(sb_w.get("j_cut_lead_sec", 0.20))
            l_trail_s = float(sb_w.get("l_cut_trail_sec", 0.25))

            vis_st_f = max(0, rate.sec_to_frames(aud_st_s + j_lead_s))
            vis_en_f = min(total_frames, rate.sec_to_frames(aud_en_s + l_trail_s))
            if vis_en_f <= vis_st_f:
                vis_st_f = rate.sec_to_frames(aud_st_s)
                vis_en_f = max(vis_st_f + 1, rate.sec_to_frames(aud_en_s))

            dur_sb_f = vis_en_f - vis_st_f
            sb_in_f = rate.sec_to_frames(float(sb_w["source_in_sec"]))
            sb_out_f = sb_in_f + dur_sb_f

            full_cards = {
                "numerical_chart",
                "comparison_matrix",
                "quotation_card",
                "document_highlight",
                "timeline_sequence",
                "chapter_end_card",
            }
            for prev_d in list(decisions):
                if prev_d.track_type == "video" and prev_d.track_index == 3 and prev_d.graphic_spec and prev_d.graphic_spec.component_type in full_cards:
                    if min(prev_d.timeline_end_frame, vis_en_f) > max(prev_d.timeline_start_frame, vis_st_f):
                        if prev_d.timeline_start_frame < vis_st_f - 15:
                            prev_d.timeline_end_frame = vis_st_f - 4
                            prev_d.source_out_frame = prev_d.timeline_end_frame - prev_d.timeline_start_frame
                        elif prev_d.timeline_end_frame > vis_en_f + 15:
                            prev_d.timeline_start_frame = vis_en_f + 4
                            prev_d.source_out_frame = prev_d.timeline_end_frame - prev_d.timeline_start_frame
                        else:
                            decisions.remove(prev_d)

            decisions.append(
                EditDecision(
                    decision_id=f"v2_{sb_w['soundbite_id']}",
                    timeline_start_frame=vis_st_f,
                    timeline_end_frame=vis_en_f,
                    source_in_frame=sb_in_f,
                    source_out_frame=sb_out_f,
                    track_type="video",
                    track_index=2,
                    role="interview_video",
                    chapter_index=int(sb_w["chapter_index"]),
                    asset_id=vid_aid,
                    media_path=v_asset.original_path,
                    source_id=str(sb_w["source_id"]),
                    beat_purpose="show_evidence",
                    duration_rationale=f"Verbatim soundbite ({sb_w['speaker_name']}) with J/L dialogue bridge [gpu_impact_punch]",
                    transform=TransformSpec(
                        motion_style="none" if v_asset.color_characteristics in ("document_scan", "game_hud_rgb") else "restrained_push",
                        fusion_macro="gpu_impact_punch",
                    ),
                    j_l_offset_frames=-rate.sec_to_frames(j_lead_s),
                )
            )

        # 3. Separate Editable Audio Stems (A1..A5)
        stem_order = [
            (1, "narration", "A1_narration", False, 0.0),
            (2, "interview_audio", "A2_interviews", False, 0.0),
            (3, "music", "A3_music", True, float(profile.audio.get("music_base_gain_db", -15.5))),
            (4, "ambience", "A4_ambience", False, 0.0),
            (5, "sfx", "A5_sfx", False, 0.0),
        ]
        for trk_idx, role_name, stem_key, is_ducked, gain_db in stem_order:
            stem_p = mix_receipt.stems[stem_key]
            decisions.append(
                EditDecision(
                    decision_id=f"a{trk_idx}_{stem_key.lower()}",
                    timeline_start_frame=0,
                    timeline_end_frame=total_frames,
                    source_in_frame=0,
                    source_out_frame=total_frames,
                    track_type="audio",
                    track_index=trk_idx,
                    role=role_name,
                    chapter_index=0,
                    asset_id=stem_key,
                    media_path=stem_p,
                    beat_purpose="carry_emotion" if role_name == "music" else "explain_claim",
                    duration_rationale=f"Editable {stem_key} stem locked to canonical timeline",
                    gain_db=gain_db,
                    duck_keyed_by_speech=is_ducked,
                )
            )

        # 4. Chapter Markers & Speech-Keyed Ducking Automation Keyframes
        seen_chapters: Dict[int, ChapterMarker] = {}
        duck_keyframes: List[tuple[int, float]] = []
        base_db = float(profile.audio.get("music_base_gain_db", -15.5))
        duck_db = base_db + float(profile.audio.get("music_duck_db", -8.5))
        sponsor_duck_db = duck_db - 4.0

        for seg_t in mix_receipt.segment_timings:
            ch_i = int(seg_t["chapter_index"])
            sf = rate.sec_to_frames(float(seg_t["start_sec"]))
            ef = rate.sec_to_frames(float(seg_t["end_sec"]))
            is_sp = bool(seg_t.get("is_sponsor", False))
            if ch_i not in seen_chapters:
                raw_title = str(seg_t["chapter_title"]).strip()
                if is_sp and not raw_title.lower().startswith("[sponsor]"):
                    raw_title = f"[Sponsor] {raw_title}"
                seen_chapters[ch_i] = ChapterMarker(
                    chapter_index=ch_i,
                    start_frame=sf,
                    title=raw_title,
                    is_sponsor=is_sp,
                )
            duck_keyframes.append((sf, sponsor_duck_db if is_sp else duck_db))
            duck_keyframes.append((ef, base_db))

        for sb_w in mix_receipt.soundbite_windows:
            sf = rate.sec_to_frames(float(sb_w["timeline_start_sec"]))
            ef = rate.sec_to_frames(float(sb_w["timeline_end_sec"]))
            duck_keyframes.append((sf, duck_db))
            duck_keyframes.append((ef, base_db))
        duck_keyframes.sort(key=lambda x: x[0])

        # 5. Deterministic 8:00+ (480s) Mid-Roll Ad-Break Planning
        midroll_markers, _ = HighCPMMonetizationEngine.plan_midroll_ad_breaks(
            spec=spec,
            rate=rate,
            segment_timings=mix_receipt.segment_timings,
            soundbite_windows=mix_receipt.soundbite_windows,
            total_frames=total_frames,
        )

        return CanonicalEditPlan(
            schema_version=PLAN_SCHEMA_VERSION,
            episode_id=spec.episode_id,
            revision_id=spec.revision_id,
            channel_id=profile.channel_id,
            profile_version=profile.profile_version,
            spec_sha256=spec.compute_spec_hash(),
            frame_rate_num=rate.num,
            frame_rate_den=rate.den,
            width=spec.width,
            height=spec.height,
            audio_sample_rate=spec.audio_sample_rate,
            total_frames=total_frames,
            decisions=decisions,
            captions=captions,
            chapter_markers=sorted(seen_chapters.values(), key=lambda m: m.chapter_index),
            ducking_envelope_keyframes=duck_keyframes,
            midroll_markers=midroll_markers,
        )
