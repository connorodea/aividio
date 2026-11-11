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
from typing import Any, Dict, List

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
    TransformSpec,
    validate_episode_spec,
)


class CanonicalTimelinePlanner:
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

        decisions: List[EditDecision] = []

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

            if shot.intentional_still_hold or asset.color_characteristics in ("document_scan", "game_hud_rgb"):
                motion_style = "none"
            else:
                motion_style = "restrained_push" if (idx % 3 == 1) else "none"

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
                    transform=TransformSpec(motion_style=motion_style),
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
                    duration_rationale=f"Verbatim soundbite ({sb_w['speaker_name']}) with J/L dialogue bridge",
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
