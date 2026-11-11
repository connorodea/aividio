"""
High-CPM & Audience Retention Editorial Beat Planner (v3 — DaVinci Resolve 21.1+ Edition)
Upgrades:
- 8-Frame Source Handles (`source_start_frame = 8`) for Resolve 21.1 `AddTransition`.
- Mandatory `0:28` Drop-Off Shield (`split_screen_5050` + `gpu_impact_punch`).
- ROI 1 High-CPM Sponsor Slot (`sponsor_lower_third` ProRes 4444 schedule across sponsor chapters).
- ROI 4 Interactive End-Screen Funnel Injection (`end_screen_funnel` ProRes 4444 across final 20s
  leaving clean 16:9 "Best for Viewer" & circular "Subscribe" safe zones + `YT_ENDSCREEN_20S_FUNNEL`).
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

FPS = 30
CANVAS_W = 1920
CANVAS_H = 1080
MAX_CUT_SEC = 5.0
HOOK_WINDOW_SEC = 30.0
HOOK_TARGET_CUT_SEC = 2.8
MIDROLL_MIN_VIDEO_SEC = 480.0
MIDROLL_MIN_SPACING_SEC = 120.0
DEFAULT_HANDLE_FRAMES = 8


@dataclass
class SrtCue:
    index: int
    start_sec: float
    end_sec: float
    text: str


@dataclass
class ResolveTransformSpec:
    zoom_x: float = 1.0
    zoom_y: float = 1.0
    pan: float = 0.0
    tilt: float = 0.0
    crop_left: float = 0.0
    crop_right: float = 0.0
    crop_top: float = 0.0
    crop_bottom: float = 0.0
    crop_retain: bool = False
    dynamic_zoom_ease: int = 3
    retime_process: int = 3
    resize_filter: int = 10
    scaling_mode: int = 3
    fusion_macro: Optional[str] = None
    transition_end_frames: int = 0


@dataclass
class TrackClipPlacement:
    track_type: str
    track_index: int
    clip_id: str
    media_path: str
    record_start_frame: int
    record_end_frame: int
    source_start_frame: int
    source_end_frame: int
    chapter_index: int
    beat_index: int
    role: str
    template_name: Optional[str] = None
    template_payload: Dict = field(default_factory=dict)
    transform: Optional[ResolveTransformSpec] = None
    audio_crossfade_frames: int = 0
    note: str = ""


@dataclass
class MidRollSlot:
    slot_index: int
    timeline_sec: float
    timeline_frame: int
    timecode: str
    chapter_index: int
    reason: str
    natural_pause_sec: float
    open_loop_prompt: str


@dataclass
class EditDecisionPlan:
    project_name: str
    episode_stem: str
    fps: int
    resolution: str
    total_duration_sec: float
    total_frames: int
    midroll_eligible: bool
    cpm_diagnostics: Dict
    placements: List[TrackClipPlacement]
    midroll_slots: List[MidRollSlot]
    retention_markers: List[Dict]

    def to_json(self, out_path: Path) -> None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def compute_box_transform(
    box_left: float,
    box_top: float,
    box_width: float,
    box_height: float,
    canvas_w: float = CANVAS_W,
    canvas_h: float = CANVAS_H,
) -> ResolveTransformSpec:
    scale_x = box_width / canvas_w
    scale_y = box_height / canvas_h
    zoom = max(scale_x, scale_y)

    needed_src_w = box_width / zoom
    needed_src_h = box_height / zoom

    crop_x_each = max(0.0, (canvas_w - needed_src_w) / 2.0)
    crop_y_each = max(0.0, (canvas_h - needed_src_h) / 2.0)

    box_cx = box_left + (box_width / 2.0)
    box_cy = box_top + (box_height / 2.0)

    pan = round(box_cx - (canvas_w / 2.0), 3)
    tilt = round((canvas_h / 2.0) - box_cy, 3)

    return ResolveTransformSpec(
        zoom_x=round(zoom, 6),
        zoom_y=round(zoom, 6),
        pan=pan,
        tilt=tilt,
        crop_left=round(crop_x_each, 3),
        crop_right=round(crop_x_each, 3),
        crop_top=round(crop_y_each, 3),
        crop_bottom=round(crop_y_each, 3),
        crop_retain=False,
        dynamic_zoom_ease=0,
        fusion_macro=None,
    )


def parse_srt_file(srt_path: Path) -> List[SrtCue]:
    if not srt_path or not srt_path.exists():
        return []
    raw = srt_path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw:
        return []
    blocks = re.split(r"\n\s*\n", raw)
    cues: List[SrtCue] = []
    tc_re = re.compile(
        r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
    )
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        m = tc_re.search(lines[1] if len(lines) > 1 else lines[0])
        text_start = 2
        if not m and lines:
            m = tc_re.search(lines[0])
            text_start = 1
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        st = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        en = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        txt = " ".join(lines[text_start:]).strip()
        cues.append(SrtCue(index=len(cues) + 1, start_sec=st, end_sec=en, text=txt))
    return cues


def frames_to_tc(frames: int, fps: int = FPS) -> str:
    f = frames % fps
    tot_s = frames // fps
    s = tot_s % 60
    m = (tot_s // 60) % 60
    h = tot_s // 3600
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"


def extract_key_sentences(narration: str) -> List[str]:
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", narration.strip()) if s.strip()]
    return sents if sents else [narration.strip() or "Verified Archival Record"]


class CPMRetentionPlanner:
    PIP_LEFT_BOX = compute_box_transform(80.0, 180.0, 806.0, 720.0)
    SPLIT_LEFT_BOX = compute_box_transform(0.0, 0.0, 958.0, 1080.0)
    SPLIT_RIGHT_BOX = compute_box_transform(962.0, 0.0, 958.0, 1080.0)
    ENDSCREEN_VIDEO_BOX = compute_box_transform(140.0, 336.0, 832.0, 468.0)

    def __init__(self, fps: int = FPS):
        self.fps = fps

    def build_plan(
        self,
        episode_stem: str,
        audio_manifest: List[dict],
        broll_manifest: List[dict],
        srt_path: Optional[Path] = None,
        graphics_dir: Optional[Path] = None,
        sfx_dir: Optional[Path] = None,
        sponsor_meta: Optional[Dict] = None,
        next_investigation_tease: str = "",
    ) -> EditDecisionPlan:
        cues = parse_srt_file(srt_path) if srt_path else []
        broll_by_ch: Dict[int, List[dict]] = {}
        for item in broll_manifest:
            broll_by_ch.setdefault(int(item["chapter"]), []).append(item)

        placements: List[TrackClipPlacement] = []
        retention_markers: List[Dict] = []

        timeline_cursor_sec = 0.0
        graphics_root = graphics_dir or Path("graphics_prores")
        sfx_root = sfx_dir or Path("sfx_cues")
        sorted_chapters = sorted(audio_manifest, key=lambda x: int(x["chapter_index"]))
        num_chapters = len(sorted_chapters)
        total_est_sec = sum(float(c["duration"]) for c in sorted_chapters)
        endscreen_start_sec = max(10.0, total_est_sec - 20.0)
        shield_28s_assigned = False
        endscreen_scheduled = False

        for c_pos, ch in enumerate(sorted_chapters):
            ch_idx = int(ch["chapter_index"])
            ch_dur = float(ch["duration"])
            ch_start_sec = timeline_cursor_sec
            ch_end_sec = ch_start_sec + ch_dur
            ch_start_f = round(ch_start_sec * self.fps)
            ch_end_f = round(ch_end_sec * self.fps)
            ch_frames = max(1, ch_end_f - ch_start_f)
            is_last_chapter = c_pos == (num_chapters - 1)
            ch_title = ch.get("title", f"CHAPTER {ch_idx:02d}")
            is_sponsor = bool(
                ch.get("is_sponsor_slot")
                or "sponsor" in ch_title.lower()
                or "partner briefing" in ch_title.lower()
            )

            placements.append(
                TrackClipPlacement(
                    track_type="audio",
                    track_index=1,
                    clip_id=f"ch{ch_idx:02d}_narration",
                    media_path=str(ch["wav_path"]),
                    record_start_frame=ch_start_f,
                    record_end_frame=ch_end_f,
                    source_start_frame=0,
                    source_end_frame=ch_frames,
                    chapter_index=ch_idx,
                    beat_index=0,
                    role="sponsor_narration" if is_sponsor else "narration",
                    audio_crossfade_frames=0 if is_last_chapter else 4,
                    note=f"Chapter {ch_idx:02d} {'Sponsor Read' if is_sponsor else 'Dialogue'}",
                )
            )

            beat_windows = self._compute_chapter_beat_windows(ch_idx, ch_start_sec, ch_dur, cues)
            ch_clips = broll_by_ch.get(ch_idx, []) or broll_manifest
            sents = extract_key_sentences(ch.get("narration", ""))
            tpl_schedule = (
                ["sponsor_lower_third"] * len(beat_windows)
                if is_sponsor
                else self._assign_templates(ch_idx, len(beat_windows))
            )

            for b_i, (b_start, b_end) in enumerate(beat_windows):
                beat_num = b_i + 1
                tpl_name = tpl_schedule[b_i]
                is_last_beat_in_ch = b_i == (len(beat_windows) - 1)

                is_28s_shield = False
                if not shield_28s_assigned and not is_sponsor and (b_start <= 28.2 <= b_end):
                    tpl_name = "split_screen_5050"
                    is_28s_shield = True
                    shield_28s_assigned = True

                # ROI 4: Suppress cluttered V3 cards during final 20s so End-Screen Funnel owns V3 cleanly
                in_endscreen_zone = is_last_chapter and (b_end > endscreen_start_sec + 0.5) and (b_start >= endscreen_start_sec - 0.5)
                if in_endscreen_zone:
                    tpl_name = "clean_broll_breather"

                rec_st_f = round(b_start * self.fps)
                rec_en_f = round(b_end * self.fps)
                dur_f = max(1, rec_en_f - rec_st_f)

                src_in_f = DEFAULT_HANDLE_FRAMES
                src_out_f = DEFAULT_HANDLE_FRAMES + dur_f

                primary_clip = ch_clips[b_i % len(ch_clips)] if ch_clips else {"path": "", "clip_id": f"ch{ch_idx:02d}_b{beat_num:02d}"}
                secondary_clip = ch_clips[(b_i + 1) % len(ch_clips)] if len(ch_clips) > 1 else primary_clip
                trans_frames = 8 if (is_last_beat_in_ch and not is_last_chapter) else 0

                if tpl_name == "split_screen_5050":
                    v1_tf = ResolveTransformSpec(
                        **{
                            **asdict(self.SPLIT_LEFT_BOX),
                            "fusion_macro": "gpu_impact_punch" if is_28s_shield else None,
                            "transition_end_frames": trans_frames,
                        }
                    )
                else:
                    macro = "gpu_impact_punch" if is_28s_shield else ("gpu_subtle_push_in" if (b_i % 2 == 0) else "gpu_subtle_pull_out")
                    v1_tf = ResolveTransformSpec(
                        zoom_x=1.0,
                        zoom_y=1.0,
                        dynamic_zoom_ease=3,
                        retime_process=3,
                        resize_filter=10,
                        scaling_mode=3,
                        fusion_macro=macro,
                        transition_end_frames=trans_frames,
                    )

                placements.append(
                    TrackClipPlacement(
                        track_type="video",
                        track_index=1,
                        clip_id=primary_clip.get("clip_id", f"ch{ch_idx:02d}_b{beat_num:02d}"),
                        media_path=str(primary_clip.get("path", "")),
                        record_start_frame=rec_st_f,
                        record_end_frame=rec_en_f,
                        source_start_frame=src_in_f,
                        source_end_frame=src_out_f,
                        chapter_index=ch_idx,
                        beat_index=beat_num,
                        role="broll_primary",
                        template_name=tpl_name,
                        transform=v1_tf,
                        note=f"V1 {tpl_name}{' [0:28 SHIELD]' if is_28s_shield else ''} ({dur_f / self.fps:.2f}s)",
                    )
                )

                if tpl_name == "pip_dossier_stamp":
                    placements.append(
                        TrackClipPlacement(
                            track_type="video",
                            track_index=2,
                            clip_id=f"{secondary_clip.get('clip_id', 'pip')}_v2_pip",
                            media_path=str(secondary_clip.get("path", "")),
                            record_start_frame=rec_st_f,
                            record_end_frame=rec_en_f,
                            source_start_frame=src_in_f,
                            source_end_frame=src_out_f,
                            chapter_index=ch_idx,
                            beat_index=beat_num,
                            role="pip_subject",
                            template_name=tpl_name,
                            transform=self.PIP_LEFT_BOX,
                            note="V2 Framed Subject inside 806x720 Dossier Window",
                        )
                    )
                elif tpl_name == "split_screen_5050":
                    placements.append(
                        TrackClipPlacement(
                            track_type="video",
                            track_index=2,
                            clip_id=f"{secondary_clip.get('clip_id', 'split')}_v2_right",
                            media_path=str(secondary_clip.get("path", "")),
                            record_start_frame=rec_st_f,
                            record_end_frame=rec_en_f,
                            source_start_frame=src_in_f,
                            source_end_frame=src_out_f,
                            chapter_index=ch_idx,
                            beat_index=beat_num,
                            role="split_right",
                            template_name=tpl_name,
                            transform=self.SPLIT_RIGHT_BOX,
                            note="V2 Right Pane (962..1920) Counter-Evidence",
                        )
                    )

                if tpl_name != "clean_broll_breather":
                    ov_mov = graphics_root / f"ch{ch_idx:02d}_b{beat_num:02d}_{tpl_name}.mov"
                    payload = self._build_template_payload(
                        tpl_name=tpl_name,
                        ch_idx=ch_idx,
                        ch_title=ch_title,
                        sents=sents,
                        beat_idx=b_i,
                        beat_dur=b_end - b_start,
                        sponsor_meta=sponsor_meta,
                    )
                    placements.append(
                        TrackClipPlacement(
                            track_type="video",
                            track_index=3,
                            clip_id=f"ov_ch{ch_idx:02d}_b{beat_num:02d}",
                            media_path=str(ov_mov),
                            record_start_frame=rec_st_f,
                            record_end_frame=rec_en_f,
                            source_start_frame=0,
                            source_end_frame=dur_f,
                            chapter_index=ch_idx,
                            beat_index=beat_num,
                            role="overlay_prores",
                            template_name=tpl_name,
                            template_payload=payload,
                            transform=ResolveTransformSpec(zoom_x=1.0, zoom_y=1.0, dynamic_zoom_ease=0),
                            note=f"V3 30fps CSS-Eased ProRes 4444 ({tpl_name})",
                        )
                    )

                    sfx_file, sfx_offset_f, sfx_len_f = self._pick_sfx_for_template(
                        tpl_name, rec_st_f, dur_f, sfx_root
                    )
                    if sfx_file:
                        placements.append(
                            TrackClipPlacement(
                                track_type="audio",
                                track_index=3,
                                clip_id=f"sfx_ch{ch_idx:02d}_b{beat_num:02d}",
                                media_path=str(sfx_file),
                                record_start_frame=sfx_offset_f,
                                record_end_frame=min(ch_end_f, sfx_offset_f + sfx_len_f),
                                source_start_frame=0,
                                source_end_frame=sfx_len_f,
                                chapter_index=ch_idx,
                                beat_index=beat_num,
                                role="sfx_hit",
                                note=f"A3 Tactile SFX for {tpl_name}",
                            )
                        )

            retention_markers.append(
                {
                    "frame": ch_start_f,
                    "color": "Purple" if is_sponsor else "Blue",
                    "name": f"CH {ch_idx:02d}: {ch_title[:36]}",
                    "note": f"Chapter {ch_idx:02d} boundary ({len(beat_windows)} dynamic beats)",
                    "duration": 1,
                }
            )
            timeline_cursor_sec = ch_end_sec

        total_dur_sec = round(timeline_cursor_sec, 3)
        total_frames = round(total_dur_sec * self.fps)

        # ROI 4: Schedule 20-Second Interactive End-Screen Funnel Overlay on Track V3
        if total_dur_sec >= 20.0:
            es_dur = min(20.0, total_dur_sec * 0.45)
            es_start_f = max(0, total_frames - round(es_dur * self.fps))
            es_frames = max(1, total_frames - es_start_f)
            es_mov = graphics_root / "episode_end_screen_funnel_20s.mov"
            tease_copy = (
                next_investigation_tease
                or f"How the Next Filing Trail Connects Directly to {episode_stem.replace('_', ' ').title()}"
            )
            placements.append(
                TrackClipPlacement(
                    track_type="video",
                    track_index=3,
                    clip_id="ov_end_screen_funnel_20s",
                    media_path=str(es_mov),
                    record_start_frame=es_start_f,
                    record_end_frame=total_frames,
                    source_start_frame=0,
                    source_end_frame=es_frames,
                    chapter_index=sorted_chapters[-1]["chapter_index"] if sorted_chapters else 1,
                    beat_index=99,
                    role="end_screen_funnel",
                    template_name="end_screen_funnel",
                    template_payload={
                        "kicker": "NEXT INVESTIGATION // CONTINUING RECORD",
                        "next_video_tease": tease_copy[:90],
                        "cta_subtext": "Open the recommended dossier below to trace where the liability moved next.",
                        "subscribe_label": "SUBSCRIBE FOR NEW FILINGS",
                        "duration_sec": round(es_frames / float(self.fps), 3),
                    },
                    transform=ResolveTransformSpec(zoom_x=1.0, zoom_y=1.0, dynamic_zoom_ease=0),
                    note="V3 Interactive 20s End-Screen Funnel (16:9 Best-for-Viewer + Subscribe Safe Zones)",
                )
            )
            retention_markers.append(
                {
                    "frame": es_start_f,
                    "color": "Pink",
                    "name": "YT_ENDSCREEN_20S_FUNNEL",
                    "note": "YouTube Interactive End-Screen Funnel (16:9 Best-for-Viewer left + Subscribe right)",
                    "duration": es_frames,
                }
            )
            endscreen_scheduled = True

        if total_dur_sec >= 30.0:
            retention_markers.append(
                {
                    "frame": 28 * self.fps,
                    "color": "Cyan",
                    "name": "YT_28S_DROPOFF_SHIELD",
                    "note": "0:28 Pattern-Interrupt Shield (Score Vacuum + 50/50 Split + GPU Impact Punch)",
                    "duration": 1,
                }
            )
            retention_markers.append(
                {
                    "frame": 30 * self.fps,
                    "color": "Green",
                    "name": "YT_30S_INTRO_BENCHMARK",
                    "note": "YouTube Analytics 30s Intro Retention Gate (>50% benchmark)",
                    "duration": 1,
                }
            )

        if total_frames > 0:
            placements.append(
                TrackClipPlacement(
                    track_type="audio",
                    track_index=2,
                    clip_id="episode_ducked_score_48k",
                    media_path=str(sfx_root / "episode_ducked_score_48k.wav"),
                    record_start_frame=0,
                    record_end_frame=total_frames,
                    source_start_frame=0,
                    source_end_frame=total_frames,
                    chapter_index=0,
                    beat_index=0,
                    role="score_bed",
                    note="A2 Voice-Keyed Sidechain-Ducked 3-Act Investigative Score",
                )
            )

        midroll_slots = self._plan_midroll_slots(audio_manifest, cues, total_dur_sec)
        for slot in midroll_slots:
            riser_len_f = min(int(1.6 * self.fps), slot.timeline_frame)
            if riser_len_f > 10:
                placements.append(
                    TrackClipPlacement(
                        track_type="audio",
                        track_index=3,
                        clip_id=f"midroll_riser_{slot.slot_index:02d}",
                        media_path=str(sfx_root / "midroll_riser.wav"),
                        record_start_frame=slot.timeline_frame - riser_len_f,
                        record_end_frame=slot.timeline_frame,
                        source_start_frame=0,
                        source_end_frame=riser_len_f,
                        chapter_index=slot.chapter_index,
                        beat_index=0,
                        role="sfx_hit",
                        note=f"Pre-Midroll Tension Riser into {slot.timecode}",
                    )
                )

        v1_cuts = [p for p in placements if p.track_type == "video" and p.track_index == 1]
        hook_cuts = [p for p in v1_cuts if p.record_start_frame < 30 * self.fps]
        max_v1_sec = max(((p.record_end_frame - p.record_start_frame) / self.fps for p in v1_cuts), default=0.0)

        cpm_diagnostics = {
            "midroll_eligible_8min": total_dur_sec >= MIDROLL_MIN_VIDEO_SEC,
            "seconds_to_8min_threshold": round(max(0.0, MIDROLL_MIN_VIDEO_SEC - total_dur_sec), 2),
            "planned_midroll_count": len(midroll_slots),
            "shield_28s_active": shield_28s_assigned,
            "end_screen_20s_funnel_active": endscreen_scheduled,
            "sponsor_slot_active": any(p.template_name == "sponsor_lower_third" for p in placements),
            "intro_30s_cut_count": len(hook_cuts),
            "intro_30s_avg_cut_sec": round(min(30.0, total_dur_sec) / max(1, len(hook_cuts)), 2),
            "total_v1_cuts": len(v1_cuts),
            "max_v1_cut_sec": round(max_v1_sec, 2),
            "templates_utilized": sorted(
                list({p.template_name for p in placements if p.track_index == 3 and p.template_name})
            ),
            "recommendation": (
                "8+ minute mid-roll ad inventory UNLOCKED with natural pause markers."
                if total_dur_sec >= MIDROLL_MIN_VIDEO_SEC
                else f"Episode is {total_dur_sec:.1f}s ({MIDROLL_MIN_VIDEO_SEC - total_dur_sec:.1f}s shy of 8:00)."
            ),
        }

        return EditDecisionPlan(
            project_name=f"PIQ_{episode_stem}_Resolve21_Master",
            episode_stem=episode_stem,
            fps=self.fps,
            resolution="1920x1080",
            total_duration_sec=total_dur_sec,
            total_frames=total_frames,
            midroll_eligible=total_dur_sec >= MIDROLL_MIN_VIDEO_SEC,
            cpm_diagnostics=cpm_diagnostics,
            placements=placements,
            midroll_slots=midroll_slots,
            retention_markers=retention_markers,
        )

    def _compute_chapter_beat_windows(
        self, ch_idx: int, ch_start_sec: float, ch_dur: float, cues: List[SrtCue]
    ) -> List[Tuple[float, float]]:
        windows: List[Tuple[float, float]] = []
        cursor = ch_start_sec
        ch_end = ch_start_sec + ch_dur
        ch_cue_ends = [c.end_sec for c in cues if (ch_start_sec + 1.5) <= c.end_sec <= (ch_end - 1.8)]

        while cursor < ch_end - 0.05:
            rem = ch_end - cursor
            in_hook = cursor < HOOK_WINDOW_SEC
            target_step = HOOK_TARGET_CUT_SEC if in_hook else 4.4

            if rem <= MAX_CUT_SEC:
                windows.append((round(cursor, 4), round(ch_end, 4)))
                break

            ideal_end = cursor + target_step
            if ch_end - ideal_end < 2.0:
                ideal_end = cursor + (rem / 2.0)

            snapped_end = ideal_end
            for ce in ch_cue_ends:
                if abs(ce - ideal_end) <= 0.40:
                    candidate = ce - (5.0 / self.fps)
                    if 1.8 <= (candidate - cursor) <= MAX_CUT_SEC and (ch_end - candidate) >= 1.8:
                        snapped_end = candidate
                        break

            if snapped_end - cursor > MAX_CUT_SEC:
                snapped_end = cursor + 4.8

            windows.append((round(cursor, 4), round(snapped_end, 4)))
            cursor = snapped_end

        return windows

    @staticmethod
    def _assign_templates(ch_idx: int, num_beats: int) -> List[str]:
        if ch_idx == 1:
            pattern = [
                "lower_left_sweep",
                "source_badge",
                "pip_dossier_stamp",
                "chapter_banner",
                "clean_broll_breather",
                "split_screen_5050",
                "source_badge",
                "progressive_cards",
                "lower_left_sweep",
            ]
        else:
            pattern = [
                "chapter_banner",
                "source_badge",
                "pip_dossier_stamp",
                "clean_broll_breather",
                "split_screen_5050",
                "source_badge",
                "progressive_cards",
                "lower_left_sweep",
            ]
        return [pattern[i % len(pattern)] for i in range(num_beats)]

    @staticmethod
    def _build_template_payload(
        tpl_name: str,
        ch_idx: int,
        ch_title: str,
        sents: List[str],
        beat_idx: int,
        beat_dur: float,
        sponsor_meta: Optional[Dict] = None,
    ) -> Dict:
        primary_sent = sents[min(beat_idx, len(sents) - 1)]
        words = primary_sent.split()

        if tpl_name == "sponsor_lower_third":
            sp = sponsor_meta or {}
            brand = sp.get("brand_name") or re.sub(r"^.*partner briefing:\s*", "", ch_title, flags=re.I).strip() or "SPONSOR"
            return {
                "disclosure_badge": "SPONSORED PARTNER",
                "sponsor_name": brand.upper(),
                "headline": sp.get("offer_headline") or "Exclusive Viewer Partner Offer",
                "subtext": f"Use code {sp.get('promo_code', 'PIQ')} — supports primary-source investigations",
                "promo_label": f"CODE: {sp.get('promo_code', 'PIQ')}",
                "offer_url": str(sp.get("offer_url", f"{brand.lower().replace(' ', '')}.com/piq")).replace("https://", ""),
                "duration_sec": round(beat_dur, 3),
            }

        if tpl_name == "chapter_banner":
            clean_title = re.sub(r"^(chapter|scene)\s*\d+\s*[:/\-–]\s*", "", ch_title, flags=re.I).strip()
            return {
                "kicker": f"CHAPTER {ch_idx:02d} // ARCHIVAL RECORD",
                "title": clean_title or ch_title,
                "subtitle": "POWER IN QUESTION INVESTIGATION",
                "duration_sec": round(beat_dur, 3),
            }

        if tpl_name == "pip_dossier_stamp":
            excerpt_words = words[:18] if len(words) >= 6 else ("Verified evidentiary record under review.").split()
            return {
                "header": f"EXHIBIT {ch_idx:02d}.{beat_idx + 1} // PRIMARY RECORD",
                "words": excerpt_words,
                "meta_html": f"<strong>CHAPTER {ch_idx:02d}:</strong> Cross-verified documentary transcript excerpt.",
                "stamp": "ON RECORD",
                "duration_sec": round(beat_dur, 3),
            }

        if tpl_name == "lower_left_sweep":
            chunk = words[:12] if words else ["CRITICAL", "EVIDENCE", "TIMELINE"]
            mid = max(1, len(chunk) // 2)
            return {
                "tag": f"KEY FINDING // CH {ch_idx:02d}",
                "lead_text": " ".join(chunk[:mid]),
                "highlight_gold": " ".join(chunk[mid : mid + 3]) or "VERIFIED RECORD",
                "tail_text": " ".join(chunk[mid + 3 :]),
                "align_right": False,
                "duration_sec": round(beat_dur, 3),
            }

        if tpl_name == "split_screen_5050":
            return {
                "badge_text": "VS",
                "left_kicker": "PUBLIC CLAIM",
                "left_title": (" ".join(words[:6]) + "...") if len(words) > 6 else primary_sent[:48],
                "right_kicker": "DOCUMENTED RECORD",
                "right_title": (
                    sents[min(beat_idx + 1, len(sents) - 1)][:52]
                    if len(sents) > 1
                    else "Archival filing & timeline discrepancy"
                ),
                "duration_sec": round(beat_dur, 3),
            }

        if tpl_name == "progressive_cards":
            card_sents = sents[:3] if len(sents) >= 3 else (sents + ["Corroborated timeline filing.", "Downstream institutional impact."])[:3]
            cards = []
            for idx_c, cs in enumerate(card_sents[:3]):
                cw = cs.split()
                cards.append(
                    {
                        "index_label": f"0{idx_c + 1} // STEP",
                        "title": " ".join(cw[:4]).rstrip(".,;:") or f"Factor 0{idx_c + 1}",
                        "body": " ".join(cw[:16]) + ("..." if len(cw) > 16 else ""),
                    }
                )
            return {
                "section_title": f"CHAPTER {ch_idx:02d} // MECHANISM BREAKDOWN",
                "cards": cards,
                "duration_sec": round(beat_dur, 3),
            }

        return {
            "source_label": f"RECORD FILE // CH-{ch_idx:02d}",
            "duration_sec": round(beat_dur, 3),
        }

    def _pick_sfx_for_template(
        self, tpl_name: str, rec_st_f: int, dur_f: int, sfx_root: Path
    ) -> Tuple[Optional[Path], int, int]:
        fps = self.fps
        if tpl_name == "chapter_banner":
            return sfx_root / "banner_whoosh.wav", rec_st_f, min(dur_f, int(0.9 * fps))
        if tpl_name == "pip_dossier_stamp":
            stamp_frame = rec_st_f + int(dur_f * 0.72)
            return sfx_root / "stamp_impact.wav", stamp_frame, max(6, min(dur_f - int(dur_f * 0.72), int(0.7 * fps)))
        if tpl_name in ("lower_left_sweep", "progressive_cards", "split_screen_5050", "sponsor_lower_third"):
            return sfx_root / "dossier_slide.wav", rec_st_f, min(dur_f, int(0.6 * fps))
        return None, rec_st_f, 0

    def _plan_midroll_slots(
        self, audio_manifest: List[dict], cues: List[SrtCue], total_dur_sec: float
    ) -> List[MidRollSlot]:
        candidates: List[Tuple[float, int, float, str]] = []
        cursor = 0.0
        for ch in sorted(audio_manifest, key=lambda x: int(x["chapter_index"])):
            idx = int(ch["chapter_index"])
            dur = float(ch["duration"])
            cursor += dur
            if ch.get("is_sponsor_slot"):
                continue
            if 65.0 <= cursor <= (total_dur_sec - 45.0):
                sents = extract_key_sentences(ch.get("narration", ""))
                hook_line = sents[-1][:80] if sents else ch.get("title", "")
                candidates.append((cursor, idx, 0.45, hook_line))

        for i in range(len(cues) - 1):
            gap = cues[i + 1].start_sec - cues[i].end_sec
            mid_t = cues[i].end_sec + (gap / 2.0)
            if gap >= 0.30 and 75.0 <= mid_t <= (total_dur_sec - 45.0):
                if cues[i].text.strip().endswith((".", "?", "!")):
                    candidates.append((mid_t, 0, round(gap, 3), cues[i].text[-75:]))

        candidates.sort(key=lambda x: x[0])

        selected: List[MidRollSlot] = []
        last_t = 0.0
        for t_sec, ch_idx, pause_s, prompt in candidates:
            min_gap = 90.0 if not selected else MIDROLL_MIN_SPACING_SEC
            if t_sec - last_t >= min_gap:
                f_num = round(t_sec * self.fps)
                selected.append(
                    MidRollSlot(
                        slot_index=len(selected) + 1,
                        timeline_sec=round(t_sec, 2),
                        timeline_frame=f_num,
                        timecode=frames_to_tc(f_num, self.fps),
                        chapter_index=ch_idx,
                        reason=(
                            "Chapter transition boundary (clean audio valley + visual reset)"
                            if ch_idx > 0
                            else f"Natural sentence boundary ({pause_s:.2f}s vocal pause)"
                        ),
                        natural_pause_sec=pause_s,
                        open_loop_prompt=prompt,
                    )
                )
                last_t = t_sec

        return selected
