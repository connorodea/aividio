"""
High-CPM & Audience Retention Editorial Beat Planner (v3.2 — DaVinci Resolve Studio 21.2+ Edition)
Upgrades:
- Rational `fractions.Fraction` frame-accurate timing (zero cumulative rounding drift).
- 8-Frame Source Handles (`source_start_frame = 8`) for Resolve 21.2 native `AddTransition`.
- All 6 GPU Fusion 21.2 `.setting` presets (`gpu_subtle_push_in`, `gpu_subtle_pull_out`,
  `gpu_impact_punch`, `gpu_document_rostrum_drift`, `gpu_parallax_pan_right`,
  `gpu_six_insider_hud_focus`) with zero back-to-back static repeats.
- 5-Track Fairlight Audio Architecture (`A1_Narration`..`A5_Subtle_Foley`) & 5-Color Resolve 21.2 Markers.
- Open-Loop Tension Mid-Roll Planner (`8:00+` / `480s` gate, `>= 90s` first slot, `125s–165s` cadence,
  strict `+/- 45s` sponsor exclusion buffer).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from fractions import Fraction
import json
import math
from pathlib import Path
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .fusion_node_generator import (
    FUSION_PRESET_NAMES,
    normalize_channel_id,
    normalize_preset_id,
    resolve_fusion_preset,
)

FPS = 30
CANVAS_W = 1920
CANVAS_H = 1080
MAX_CUT_SEC = 5.0
HOOK_WINDOW_SEC = 30.0
HOOK_TARGET_CUT_SEC = 2.8
MIN_EVIDENCE_HOLD_SEC = 3.2
MIDROLL_MIN_VIDEO_SEC = 480.0
MIDROLL_FIRST_SLOT_MIN_SEC = 90.0
MIDROLL_MIN_SPACING_SEC = 125.0
MIDROLL_MAX_SPACING_SEC = 165.0
SPONSOR_EXCLUSION_BUFFER_SEC = 45.0
MIDROLL_TAIL_BUFFER_SEC = 45.0
DEFAULT_HANDLE_FRAMES = 8

RESOLVE_21_2_MARKER_COLORS: Tuple[str, ...] = (
    "Blue",
    "Yellow",
    "Cyan",
    "Purple",
    "Green",
)

FAIRLIGHT_AUDIO_ROLES: Dict[int, str] = {
    1: "A1_Narration",
    2: "A2_Archival_Soundbites",
    3: "A3_Music_Bed",
    4: "A4_Room_Ambience",
    5: "A5_Subtle_Foley",
}

EVIDENCE_HOLD_TEMPLATES: Tuple[str, ...] = (
    "quotation_card",
    "document_highlight",
)

OPEN_LOOP_TENSION_PATTERNS: Tuple[Tuple[str, float, str], ...] = (
    (r"\?\s*[\"'”’)\]]*\s*$", 2.1, "interrogative_cliffhanger"),
    (r"\b(?:why|how\s+did|what\s+happened|who\s+authorized|where\s+did)\b", 1.4, "open_question"),
    (r"\b(?:until|however|but\s+when|except|yet\s+within|then\s+came)\b", 1.35, "contrast_pivot"),
    (
        r"\b(?:buried|hidden|discrepancy|contradict\w*|unexplained|footnote|hours\s+before|nobody\s+noticed|sealed|redacted)\b",
        1.25,
        "evidentiary_hook",
    ),
    (r"\b(?:exhibit|filing|page\s+\d+|table\s+[a-z0-9\-]+|clause|ledger|transfer)\b", 0.65, "primary_record_anchor"),
)


def fps_to_fraction(fps: int | float | str | Fraction = FPS) -> Fraction:
    if isinstance(fps, Fraction):
        if fps <= 0:
            raise ValueError(f"FPS must be positive, got {fps}")
        return fps
    if isinstance(fps, int):
        if fps <= 0:
            raise ValueError(f"FPS must be positive, got {fps}")
        return Fraction(fps, 1)
    frac = Fraction(str(fps)).limit_denominator(1001)
    if frac <= 0:
        raise ValueError(f"FPS must be positive, got {fps}")
    return frac


def sec_to_frames_rational(seconds: float | int | str | Fraction, fps: int | float | str | Fraction = FPS) -> int:
    s_frac = seconds if isinstance(seconds, Fraction) else Fraction(str(seconds))
    fps_frac = fps_to_fraction(fps)
    return int(round(s_frac * fps_frac))


def frames_to_sec_rational(frames: int, fps: int | float | str | Fraction = FPS) -> Fraction:
    return Fraction(int(frames), 1) / fps_to_fraction(fps)


def format_mmss(seconds: float | Fraction) -> str:
    tot_sec = max(0, int(round(float(seconds))))
    mins = tot_sec // 60
    secs = tot_sec % 60
    return f"{mins:02d}:{secs:02d}"


def score_open_loop_tension(
    text: str,
    is_chapter_hinge: bool = False,
    pause_sec: float = 0.35,
    next_text: str = "",
) -> Tuple[float, bool, str]:
    clean = (text or "").strip()
    tail = clean[-180:] if len(clean) > 180 else clean
    bonus = 0.0
    signals: List[str] = []

    for pat, weight, label in OPEN_LOOP_TENSION_PATTERNS:
        if re.search(pat, tail, flags=re.IGNORECASE):
            bonus += weight
            signals.append(label)

    nxt = (next_text or "").strip()[:100]
    if is_chapter_hinge and nxt and re.search(
        r"^\s*(?:until|however|but\s+when|yet|within\s+\d+|twenty-four\s+hours|seventy-two\s+hours|three\s+days)\b",
        nxt,
        flags=re.IGNORECASE,
    ):
        bonus += 0.55
        signals.append("next_chapter_pivot")

    terminal_ok = tail.rstrip("\"'”’)] ").endswith((".", "?", "!", "…"))
    pause_bonus = min(0.45, max(0.0, float(pause_sec)) * 0.5)
    base = 2.0 if is_chapter_hinge else 1.0
    total = round(base + (0.25 if terminal_ok else 0.0) + pause_bonus + min(4.5, bonus), 3)
    has_open_loop = len(signals) > 0
    if is_chapter_hinge and has_open_loop:
        reason = "Open-loop chapter cliffhanger (high-retention ad-break hinge)"
    elif has_open_loop:
        reason = f"Open-loop tension pause ({pause_sec:.2f}s vocal valley)"
    elif is_chapter_hinge:
        reason = "Chapter transition boundary (clean audio valley + visual reset)"
    else:
        reason = f"Natural sentence boundary ({pause_sec:.2f}s vocal pause)"
    return total, has_open_loop, reason


def has_open_loop_tension(text: str) -> bool:
    return score_open_loop_tension(text, is_chapter_hinge=False)[1]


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
    mmss: str = ""
    open_loop_score: float = 0.0

    def __post_init__(self) -> None:
        if not self.mmss:
            self.mmss = format_mmss(self.timeline_sec)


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
    nominal = max(1, int(round(float(fps_to_fraction(fps)))))
    f = int(frames) % nominal
    tot_s = int(frames) // nominal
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

    def __init__(self, fps: int = FPS, channel_id: str = "power_in_question"):
        self.fps = fps
        self.fps_frac = fps_to_fraction(fps)
        self.channel_id = normalize_channel_id(channel_id)

    @staticmethod
    def _is_sponsor_chapter(ch: dict) -> bool:
        ch_title = str(ch.get("title", "")).lower()
        return bool(
            ch.get("is_sponsor_slot")
            or ch.get("is_sponsor")
            or "sponsor" in ch_title
            or "partner briefing" in ch_title
        )

    def _select_v1_fusion_macro(
        self,
        *,
        channel_id: str,
        ch_idx: int,
        beat_idx: int,
        tpl_name: str,
        primary_clip: dict,
        is_28s_shield: bool,
        previous_macro: str,
    ) -> Optional[str]:
        if tpl_name == "split_screen_5050":
            return "gpu_impact_punch" if is_28s_shield else None

        explicit = normalize_preset_id(
            str(primary_clip.get("fusion_macro") or primary_clip.get("preset") or primary_clip.get("motion_style") or "")
        )
        if explicit:
            if explicit == previous_macro and not is_28s_shield:
                return resolve_fusion_preset(
                    channel_id=channel_id,
                    beat_index=beat_idx + 1,
                    previous_preset=previous_macro,
                )
            return explicit

        if is_28s_shield or (ch_idx == 1 and beat_idx == 0):
            return "gpu_impact_punch"

        is_doc = bool(
            primary_clip.get("is_document")
            or primary_clip.get("is_rostrum")
            or tpl_name in ("quotation_card", "document_highlight", "pip_dossier_stamp")
        )
        is_hud = bool(
            primary_clip.get("is_hud")
            or tpl_name in ("gaming_screenshot_annotation", "gaming_zoom_loupe")
        )
        if channel_id == "six_insider" and (is_hud or beat_idx % 4 == 0):
            cand = "gpu_six_insider_hud_focus"
            if cand != previous_macro:
                return cand

        if is_doc and previous_macro != "gpu_document_rostrum_drift":
            return "gpu_document_rostrum_drift"

        if tpl_name in ("progressive_cards", "timeline_sequence", "map_location_callout") and previous_macro != "gpu_parallax_pan_right":
            return "gpu_parallax_pan_right"

        return resolve_fusion_preset(
            channel_id=channel_id,
            beat_index=beat_idx,
            is_document=is_doc,
            is_hud=is_hud,
            previous_preset=previous_macro,
        )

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
        channel_id: Optional[str] = None,
    ) -> EditDecisionPlan:
        norm_channel = normalize_channel_id(channel_id or self.channel_id)
        cues = parse_srt_file(srt_path) if srt_path else []
        broll_by_ch: Dict[int, List[dict]] = {}
        for item in broll_manifest:
            broll_by_ch.setdefault(int(item["chapter"]), []).append(item)

        placements: List[TrackClipPlacement] = []
        retention_markers: List[Dict] = []

        timeline_cursor_frac = Fraction(0, 1)
        graphics_root = graphics_dir or Path("graphics_prores")
        sfx_root = sfx_dir or Path("sfx_cues")
        sorted_chapters = sorted(audio_manifest, key=lambda x: int(x["chapter_index"]))
        num_chapters = len(sorted_chapters)
        total_est_frac = sum((Fraction(str(c["duration"])) for c in sorted_chapters), Fraction(0, 1))
        total_est_sec = float(total_est_frac)
        endscreen_start_sec = max(10.0, total_est_sec - 20.0)
        shield_28s_assigned = False
        endscreen_scheduled = False
        previous_v1_macro = ""
        min_evidence_hold_f = math.ceil(float(Fraction("3.2") * self.fps_frac))

        for c_pos, ch in enumerate(sorted_chapters):
            ch_idx = int(ch["chapter_index"])
            ch_dur_frac = Fraction(str(ch["duration"]))
            ch_dur = float(ch_dur_frac)
            ch_start_frac = timeline_cursor_frac
            ch_end_frac = ch_start_frac + ch_dur_frac
            ch_start_sec = float(ch_start_frac)
            ch_start_f = sec_to_frames_rational(ch_start_frac, self.fps_frac)
            ch_end_f = sec_to_frames_rational(ch_end_frac, self.fps_frac)
            ch_frames = max(1, ch_end_f - ch_start_f)
            is_last_chapter = c_pos == (num_chapters - 1)
            ch_title = ch.get("title", f"CHAPTER {ch_idx:02d}")
            is_sponsor = self._is_sponsor_chapter(ch)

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
                    note=f"A1_Narration Chapter {ch_idx:02d} {'Sponsor Read' if is_sponsor else 'Dialogue'}",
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

                primary_clip = (
                    ch_clips[b_i % len(ch_clips)]
                    if ch_clips
                    else {"path": "", "clip_id": f"ch{ch_idx:02d}_b{beat_num:02d}"}
                )
                secondary_clip = ch_clips[(b_i + 1) % len(ch_clips)] if len(ch_clips) > 1 else primary_clip
                is_soundbite_beat = bool(primary_clip.get("is_soundbite") or primary_clip.get("soundbite_path"))

                is_28s_shield = False
                if not shield_28s_assigned and not is_sponsor and not is_soundbite_beat and (b_start <= 28.2 <= b_end):
                    tpl_name = "split_screen_5050"
                    is_28s_shield = True
                    shield_28s_assigned = True

                # Block V3 clutter over V2 soundbites (only lower_third_source_badge permitted)
                if is_soundbite_beat:
                    tpl_name = "lower_third_source_badge"

                # ROI 4: Suppress cluttered V3 cards during final 20s so End-Screen Funnel owns V3 cleanly
                in_endscreen_zone = (
                    is_last_chapter
                    and (b_end > endscreen_start_sec + 0.5)
                    and (b_start >= endscreen_start_sec - 0.5)
                    and not is_soundbite_beat
                )
                if in_endscreen_zone:
                    tpl_name = "clean_broll_breather"

                rec_st_f = ch_start_f if b_i == 0 else sec_to_frames_rational(b_start, self.fps_frac)
                rec_en_f = ch_end_f if is_last_beat_in_ch else sec_to_frames_rational(b_end, self.fps_frac)
                if rec_en_f <= rec_st_f:
                    rec_en_f = rec_st_f + 1
                dur_f = max(1, rec_en_f - rec_st_f)

                src_in_f = DEFAULT_HANDLE_FRAMES
                src_out_f = DEFAULT_HANDLE_FRAMES + dur_f
                trans_frames = 8 if (is_last_beat_in_ch and not is_last_chapter) else 0

                macro = self._select_v1_fusion_macro(
                    channel_id=norm_channel,
                    ch_idx=ch_idx,
                    beat_idx=b_i,
                    tpl_name=tpl_name,
                    primary_clip=primary_clip,
                    is_28s_shield=is_28s_shield,
                    previous_macro=previous_v1_macro,
                )
                if macro:
                    previous_v1_macro = macro

                if tpl_name == "split_screen_5050":
                    v1_tf = ResolveTransformSpec(
                        **{
                            **asdict(self.SPLIT_LEFT_BOX),
                            "fusion_macro": macro,
                            "transition_end_frames": trans_frames,
                        }
                    )
                else:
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
                        note=f"V1 {tpl_name}{' [0:28 SHIELD]' if is_28s_shield else ''} ({dur_f / float(self.fps_frac):.2f}s)",
                    )
                )

                if is_soundbite_beat:
                    sb_media = str(primary_clip.get("soundbite_path") or primary_clip.get("path", ""))
                    placements.append(
                        TrackClipPlacement(
                            track_type="video",
                            track_index=2,
                            clip_id=f"{primary_clip.get('clip_id', 'sb')}_v2_soundbite",
                            media_path=sb_media,
                            record_start_frame=rec_st_f,
                            record_end_frame=rec_en_f,
                            source_start_frame=src_in_f,
                            source_end_frame=src_out_f,
                            chapter_index=ch_idx,
                            beat_index=beat_num,
                            role="archival_soundbite",
                            template_name="lower_third_source_badge",
                            transform=ResolveTransformSpec(zoom_x=1.0, zoom_y=1.0, fusion_macro="gpu_impact_punch"),
                            note="V2 Archival Soundbite Cutaway",
                        )
                    )
                    sb_wav = primary_clip.get("soundbite_wav_path")
                    if sb_wav and Path(str(sb_wav)).exists():
                        placements.append(
                            TrackClipPlacement(
                                track_type="audio",
                                track_index=2,
                                clip_id=f"{primary_clip.get('clip_id', 'sb')}_a2_soundbite",
                                media_path=str(sb_wav),
                                record_start_frame=rec_st_f,
                                record_end_frame=rec_en_f,
                                source_start_frame=0,
                                source_end_frame=dur_f,
                                chapter_index=ch_idx,
                                beat_index=beat_num,
                                role="A2_Archival_Soundbites",
                                note="A2_Archival_Soundbites Verbatim Audio",
                            )
                        )
                elif tpl_name == "pip_dossier_stamp":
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
                    ov_end_f = (
                        max(rec_en_f, rec_st_f + min_evidence_hold_f)
                        if tpl_name in EVIDENCE_HOLD_TEMPLATES
                        else rec_en_f
                    )
                    ov_dur_f = max(1, ov_end_f - rec_st_f)
                    ov_dur_sec = float(frames_to_sec_rational(ov_dur_f, self.fps_frac))
                    ov_mov = graphics_root / f"ch{ch_idx:02d}_b{beat_num:02d}_{tpl_name}.mov"
                    payload = self._build_template_payload(
                        tpl_name=tpl_name,
                        ch_idx=ch_idx,
                        ch_title=ch_title,
                        sents=sents,
                        beat_idx=b_i,
                        beat_dur=max(MIN_EVIDENCE_HOLD_SEC, ov_dur_sec) if tpl_name in EVIDENCE_HOLD_TEMPLATES else ov_dur_sec,
                        sponsor_meta=sponsor_meta,
                    )
                    placements.append(
                        TrackClipPlacement(
                            track_type="video",
                            track_index=3,
                            clip_id=f"ov_ch{ch_idx:02d}_b{beat_num:02d}",
                            media_path=str(ov_mov),
                            record_start_frame=rec_st_f,
                            record_end_frame=ov_end_f,
                            source_start_frame=0,
                            source_end_frame=ov_dur_f,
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
                                track_index=5,
                                clip_id=f"sfx_ch{ch_idx:02d}_b{beat_num:02d}",
                                media_path=str(sfx_file),
                                record_start_frame=sfx_offset_f,
                                record_end_frame=min(ch_end_f, sfx_offset_f + sfx_len_f),
                                source_start_frame=0,
                                source_end_frame=sfx_len_f,
                                chapter_index=ch_idx,
                                beat_index=beat_num,
                                role="sfx_hit",
                                note=f"A5_Subtle_Foley Tactile Accent for {tpl_name}",
                            )
                        )

            ch_mmss = format_mmss(ch_start_sec)
            if is_sponsor:
                excl_st = format_mmss(max(0.0, ch_start_sec - SPONSOR_EXCLUSION_BUFFER_SEC))
                excl_en = format_mmss(min(total_est_sec, float(ch_end_frac) + SPONSOR_EXCLUSION_BUFFER_SEC))
                marker_note = (
                    f"Native Sponsor Slot @ {ch_mmss} | +/-45s Mid-Roll Exclusion [{excl_st}-{excl_en}]"
                )
            else:
                marker_note = f"Chapter {ch_idx:02d} boundary @ {ch_mmss} ({len(beat_windows)} dynamic beats)"

            retention_markers.append(
                {
                    "frame": ch_start_f,
                    "color": "Purple" if is_sponsor else "Blue",
                    "name": f"CH {ch_idx:02d}: {ch_title[:36]}",
                    "note": marker_note,
                    "duration": ch_frames if is_sponsor else 1,
                }
            )
            timeline_cursor_frac = ch_end_frac

        total_frames = sec_to_frames_rational(timeline_cursor_frac, self.fps_frac)
        total_dur_sec = round(float(frames_to_sec_rational(total_frames, self.fps_frac)), 3)

        # ROI 4: Schedule 20-Second Interactive End-Screen Funnel Overlay on Track V3
        if total_dur_sec >= 20.0:
            es_dur = min(20.0, total_dur_sec * 0.45)
            es_start_f = max(0, total_frames - sec_to_frames_rational(es_dur, self.fps_frac))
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
                        "duration_sec": round(float(frames_to_sec_rational(es_frames, self.fps_frac)), 3),
                    },
                    transform=ResolveTransformSpec(zoom_x=1.0, zoom_y=1.0, dynamic_zoom_ease=0),
                    note="V3 Interactive 20s End-Screen Funnel (16:9 Best-for-Viewer + Subscribe Safe Zones)",
                )
            )
            retention_markers.append(
                {
                    "frame": es_start_f,
                    "color": "Blue",
                    "name": "YT_ENDSCREEN_20S_FUNNEL",
                    "note": f"YouTube Interactive End-Screen Funnel @ {format_mmss(frames_to_sec_rational(es_start_f, self.fps_frac))}",
                    "duration": es_frames,
                }
            )
            endscreen_scheduled = True

        if total_dur_sec >= 30.0:
            retention_markers.append(
                {
                    "frame": sec_to_frames_rational(28, self.fps_frac),
                    "color": "Cyan",
                    "name": "YT_28S_DROPOFF_SHIELD",
                    "note": "0:28 Pattern-Interrupt Shield (Score Vacuum + 50/50 Split + GPU Impact Punch)",
                    "duration": 1,
                }
            )
            retention_markers.append(
                {
                    "frame": sec_to_frames_rational(30, self.fps_frac),
                    "color": "Green",
                    "name": "YT_30S_INTRO_BENCHMARK",
                    "note": "0:30 YouTube Analytics Intro Retention Gate (>50% benchmark)",
                    "duration": 1,
                }
            )

        if total_frames > 0:
            placements.append(
                TrackClipPlacement(
                    track_type="audio",
                    track_index=3,
                    clip_id="episode_ducked_score_48k",
                    media_path=str(sfx_root / "episode_ducked_score_48k.wav"),
                    record_start_frame=0,
                    record_end_frame=total_frames,
                    source_start_frame=0,
                    source_end_frame=total_frames,
                    chapter_index=0,
                    beat_index=0,
                    role="score_bed",
                    note="A3_Music_Bed Voice-Keyed Sidechain-Ducked 3-Act Investigative Score",
                )
            )
            ambience_wav = sfx_root / "room_ambience_48k.wav"
            if ambience_wav.exists():
                placements.append(
                    TrackClipPlacement(
                        track_type="audio",
                        track_index=4,
                        clip_id="episode_room_ambience_48k",
                        media_path=str(ambience_wav),
                        record_start_frame=0,
                        record_end_frame=total_frames,
                        source_start_frame=0,
                        source_end_frame=total_frames,
                        chapter_index=0,
                        beat_index=0,
                        role="room_ambience",
                        note="A4_Room_Ambience Broadcast Room Tone",
                    )
                )

        soundbite_ranges = [
            (
                float(frames_to_sec_rational(p.record_start_frame, self.fps_frac)),
                float(frames_to_sec_rational(p.record_end_frame, self.fps_frac)),
            )
            for p in placements
            if p.track_type == "video" and p.track_index == 2 and p.role == "archival_soundbite"
        ]
        midroll_slots = self._plan_midroll_slots(
            audio_manifest,
            cues,
            total_dur_sec,
            soundbite_ranges=soundbite_ranges,
        )
        for slot in midroll_slots:
            riser_len_f = min(sec_to_frames_rational(Fraction("1.6"), self.fps_frac), slot.timeline_frame)
            if riser_len_f > 10:
                placements.append(
                    TrackClipPlacement(
                        track_type="audio",
                        track_index=5,
                        clip_id=f"midroll_riser_{slot.slot_index:02d}",
                        media_path=str(sfx_root / "midroll_riser.wav"),
                        record_start_frame=slot.timeline_frame - riser_len_f,
                        record_end_frame=slot.timeline_frame,
                        source_start_frame=0,
                        source_end_frame=riser_len_f,
                        chapter_index=slot.chapter_index,
                        beat_index=0,
                        role="sfx_hit",
                        note=f"A5_Subtle_Foley Pre-Midroll Tension Riser into {slot.mmss} ({slot.timecode})",
                    )
                )

        v1_cuts = [p for p in placements if p.track_type == "video" and p.track_index == 1]
        hook_cuts = [p for p in v1_cuts if p.record_start_frame < sec_to_frames_rational(30, self.fps_frac)]
        max_v1_sec = max(
            (float(frames_to_sec_rational(p.record_end_frame - p.record_start_frame, self.fps_frac)) for p in v1_cuts),
            default=0.0,
        )
        open_loop_hits = sum(1 for s in midroll_slots if has_open_loop_tension(s.open_loop_prompt) or "Open-loop" in s.reason)

        cpm_diagnostics = {
            "midroll_eligible_8min": total_dur_sec >= MIDROLL_MIN_VIDEO_SEC,
            "seconds_to_8min_threshold": round(max(0.0, MIDROLL_MIN_VIDEO_SEC - total_dur_sec), 2),
            "planned_midroll_count": len(midroll_slots),
            "open_loop_midroll_count": open_loop_hits,
            "sponsor_exclusion_buffer_sec": SPONSOR_EXCLUSION_BUFFER_SEC,
            "shield_28s_active": shield_28s_assigned,
            "end_screen_20s_funnel_active": endscreen_scheduled,
            "sponsor_slot_active": any(p.template_name == "sponsor_lower_third" for p in placements),
            "intro_30s_cut_count": len(hook_cuts),
            "intro_30s_avg_cut_sec": round(min(30.0, total_dur_sec) / max(1, len(hook_cuts)), 2),
            "total_v1_cuts": len(v1_cuts),
            "max_v1_cut_sec": round(max_v1_sec, 2),
            "fusion_presets_supported": list(FUSION_PRESET_NAMES),
            "fusion_presets_utilized": sorted(
                {p.transform.fusion_macro for p in v1_cuts if p.transform and p.transform.fusion_macro}
            ),
            "templates_utilized": sorted(
                list({p.template_name for p in placements if p.track_index == 3 and p.template_name})
            ),
            "recommendation": (
                "8+ minute mid-roll ad inventory UNLOCKED with open-loop tension markers."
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
        fps_f = float(self.fps_frac)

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
                    candidate = ce - (5.0 / fps_f)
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
        safe_dur = round(max(MIN_EVIDENCE_HOLD_SEC, beat_dur) if tpl_name in EVIDENCE_HOLD_TEMPLATES else beat_dur, 3)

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
                "duration_sec": safe_dur,
            }

        if tpl_name == "chapter_banner":
            clean_title = re.sub(r"^(chapter|scene)\s*\d+\s*[:/\-–]\s*", "", ch_title, flags=re.I).strip()
            return {
                "kicker": f"CHAPTER {ch_idx:02d} // ARCHIVAL RECORD",
                "title": clean_title or ch_title,
                "subtitle": "POWER IN QUESTION INVESTIGATION",
                "duration_sec": safe_dur,
            }

        if tpl_name == "pip_dossier_stamp":
            excerpt_words = words[:18] if len(words) >= 6 else ("Verified evidentiary record under review.").split()
            return {
                "header": f"EXHIBIT {ch_idx:02d}.{beat_idx + 1} // PRIMARY RECORD",
                "words": excerpt_words,
                "meta_html": f"<strong>CHAPTER {ch_idx:02d}:</strong> Cross-verified documentary transcript excerpt.",
                "stamp": "ON RECORD",
                "duration_sec": safe_dur,
            }

        if tpl_name == "quotation_card":
            return {
                "quote_text": primary_sent[:180],
                "speaker": f"PRIMARY FILING // CHAPTER {ch_idx:02d}",
                "source_citation": ch_title,
                "duration_sec": safe_dur,
            }

        if tpl_name == "document_highlight":
            return {
                "document_title": f"EXHIBIT {ch_idx:02d}.{beat_idx + 1} // {ch_title[:42]}",
                "excerpt_text": primary_sent[:180],
                "callout_badge": "PRIMARY RECORD",
                "duration_sec": safe_dur,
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
                "duration_sec": safe_dur,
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
                "duration_sec": safe_dur,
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
                "duration_sec": safe_dur,
            }

        return {
            "source_label": f"RECORD FILE // CH-{ch_idx:02d}",
            "duration_sec": safe_dur,
        }

    def _pick_sfx_for_template(
        self, tpl_name: str, rec_st_f: int, dur_f: int, sfx_root: Path
    ) -> Tuple[Optional[Path], int, int]:
        fps_f = float(self.fps_frac)
        if tpl_name == "chapter_banner":
            return sfx_root / "banner_whoosh.wav", rec_st_f, min(dur_f, int(0.9 * fps_f))
        if tpl_name == "pip_dossier_stamp":
            stamp_frame = rec_st_f + int(dur_f * 0.72)
            return sfx_root / "stamp_impact.wav", stamp_frame, max(6, min(dur_f - int(dur_f * 0.72), int(0.7 * fps_f)))
        if tpl_name in (
            "lower_left_sweep",
            "progressive_cards",
            "split_screen_5050",
            "sponsor_lower_third",
            "quotation_card",
            "document_highlight",
        ):
            return sfx_root / "dossier_slide.wav", rec_st_f, min(dur_f, int(0.6 * fps_f))
        return None, rec_st_f, 0

    def _plan_midroll_slots(
        self,
        audio_manifest: List[dict],
        cues: List[SrtCue],
        total_dur_sec: float,
        soundbite_ranges: Sequence[Tuple[float, float]] = (),
    ) -> List[MidRollSlot]:
        if total_dur_sec < MIDROLL_MIN_VIDEO_SEC:
            return []

        ordered_ch = sorted(audio_manifest, key=lambda x: int(x["chapter_index"]))
        sponsor_zones: List[Tuple[float, float]] = []
        raw_candidates: List[Tuple[float, int, float, str, float, bool, str]] = []

        cursor = 0.0
        for pos, ch in enumerate(ordered_ch):
            idx = int(ch["chapter_index"])
            dur = float(ch["duration"])
            ch_start = cursor
            ch_end = cursor + dur
            cursor = ch_end
            is_sp = self._is_sponsor_chapter(ch)
            if is_sp:
                sponsor_zones.append(
                    (
                        max(0.0, ch_start - SPONSOR_EXCLUSION_BUFFER_SEC),
                        min(total_dur_sec, ch_end + SPONSOR_EXCLUSION_BUFFER_SEC),
                    )
                )
                continue

            sents = extract_key_sentences(ch.get("narration", ""))
            nxt_narration = str(ordered_ch[pos + 1].get("narration", "")) if (pos + 1) < len(ordered_ch) else ""
            hook_line = sents[-1][:96] if sents else str(ch.get("title", ""))
            sc, has_ol, reason = score_open_loop_tension(
                hook_line, is_chapter_hinge=True, pause_sec=0.45, next_text=nxt_narration
            )
            raw_candidates.append((ch_end, idx, 0.45, hook_line, sc, has_ol, reason))

            # Interpolate sentence-level open-loop breaks inside chapters so 125s-165s cadence works even without full SRT
            if len(sents) >= 2 and dur >= 24.0:
                word_counts = [max(1, len(s.split())) for s in sents]
                tot_words = sum(word_counts)
                cum_w = 0
                for s_i, sent in enumerate(sents[:-1]):
                    cum_w += word_counts[s_i]
                    sent_t = ch_start + dur * (cum_w / float(tot_words))
                    if (ch_start + 8.0) <= sent_t <= (ch_end - 8.0):
                        s_sc, s_ol, s_reason = score_open_loop_tension(
                            sent, is_chapter_hinge=False, pause_sec=0.35, next_text=sents[s_i + 1]
                        )
                        raw_candidates.append((sent_t, idx, 0.35, sent[:96], s_sc, s_ol, s_reason))

        for i in range(len(cues) - 1):
            gap = cues[i + 1].start_sec - cues[i].end_sec
            mid_t = cues[i].end_sec + (gap / 2.0)
            if gap >= 0.25 and cues[i].text.strip().rstrip("\"'”’)] ").endswith((".", "?", "!")):
                c_sc, c_ol, c_reason = score_open_loop_tension(
                    cues[i].text,
                    is_chapter_hinge=False,
                    pause_sec=round(gap, 3),
                    next_text=cues[i + 1].text,
                )
                raw_candidates.append((mid_t, 0, round(gap, 3), cues[i].text[-96:], c_sc, c_ol, c_reason))

        return self._select_cadenced_midrolls(
            raw_candidates=raw_candidates,
            total_dur_sec=total_dur_sec,
            sponsor_zones=sponsor_zones,
            soundbite_ranges=soundbite_ranges,
        )

    def _select_cadenced_midrolls(
        self,
        raw_candidates: Sequence[Tuple[float, int, float, str, float, bool, str]],
        total_dur_sec: float,
        sponsor_zones: Sequence[Tuple[float, float]],
        soundbite_ranges: Sequence[Tuple[float, float]] = (),
    ) -> List[MidRollSlot]:
        if total_dur_sec < MIDROLL_MIN_VIDEO_SEC:
            return []

        max_allowed_sec = total_dur_sec - MIDROLL_TAIL_BUFFER_SEC
        valid: List[Tuple[float, int, float, str, float, bool, str]] = []
        for cand in raw_candidates:
            t_sec = cand[0]
            if t_sec < MIDROLL_FIRST_SLOT_MIN_SEC or t_sec > max_allowed_sec:
                continue
            if any(z0 <= t_sec <= z1 for z0, z1 in sponsor_zones):
                continue
            if any((sb0 - 2.0) <= t_sec <= (sb1 + 2.0) for sb0, sb1 in soundbite_ranges):
                continue
            valid.append(cand)

        if not valid:
            return []

        valid.sort(key=lambda x: (round(x[0], 2), -x[4]))
        deduped: List[Tuple[float, int, float, str, float, bool, str]] = []
        for item in valid:
            if deduped and abs(item[0] - deduped[-1][0]) < 1.5:
                if item[4] > deduped[-1][4]:
                    deduped[-1] = item
            else:
                deduped.append(item)

        selected: List[MidRollSlot] = []
        cursor_idx = 0
        n = len(deduped)

        while cursor_idx < n:
            if not selected:
                min_t = MIDROLL_FIRST_SLOT_MIN_SEC
                max_t = min(max_allowed_sec, MIDROLL_FIRST_SLOT_MIN_SEC + 55.0)
                ideal_t = 105.0
            else:
                min_t = selected[-1].timeline_sec + MIDROLL_MIN_SPACING_SEC
                max_t = min(max_allowed_sec, selected[-1].timeline_sec + MIDROLL_MAX_SPACING_SEC)
                ideal_t = selected[-1].timeline_sec + 145.0

            while cursor_idx < n and deduped[cursor_idx][0] < min_t:
                cursor_idx += 1
            if cursor_idx >= n:
                break

            in_window = [c for c in deduped[cursor_idx:] if min_t <= c[0] <= max_t]
            if in_window:
                best = max(
                    in_window,
                    key=lambda c: (1 if c[5] else 0, round(c[4], 2), -abs(c[0] - ideal_t)),
                )
            else:
                first_after = deduped[cursor_idx]
                lookahead = [c for c in deduped[cursor_idx:] if c[0] <= min(max_allowed_sec, first_after[0] + 20.0)]
                best = max(
                    lookahead,
                    key=lambda c: (1 if c[5] else 0, round(c[4], 2), -c[0]),
                )

            t_sec, ch_idx, pause_s, prompt, sc, _has_ol, reason = best
            f_num = sec_to_frames_rational(t_sec, self.fps_frac)
            exact_sec = round(float(frames_to_sec_rational(f_num, self.fps_frac)), 2)
            selected.append(
                MidRollSlot(
                    slot_index=len(selected) + 1,
                    timeline_sec=exact_sec,
                    timeline_frame=f_num,
                    timecode=frames_to_tc(f_num, self.fps),
                    chapter_index=ch_idx,
                    reason=reason,
                    natural_pause_sec=pause_s,
                    open_loop_prompt=prompt,
                    mmss=format_mmss(exact_sec),
                    open_loop_score=sc,
                )
            )
            while cursor_idx < n and deduped[cursor_idx][0] <= t_sec:
                cursor_idx += 1

        return selected

    @classmethod
    def replan_midrolls_for_plan(cls, plan: EditDecisionPlan) -> List[MidRollSlot]:
        fps_frac = fps_to_fraction(plan.fps)
        total_sec = float(frames_to_sec_rational(plan.total_frames, fps_frac))
        if total_sec < MIDROLL_MIN_VIDEO_SEC:
            return []

        planner = cls(fps=plan.fps)
        sponsor_zones: List[Tuple[float, float]] = []
        soundbite_ranges: List[Tuple[float, float]] = []
        raw_candidates: List[Tuple[float, int, float, str, float, bool, str]] = []

        for pl in plan.placements:
            st_s = float(frames_to_sec_rational(pl.record_start_frame, fps_frac))
            en_s = float(frames_to_sec_rational(pl.record_end_frame, fps_frac))
            if pl.role == "sponsor_narration" or pl.template_name in ("sponsor_lower_third", "sponsor_disclosure_card"):
                sponsor_zones.append(
                    (max(0.0, st_s - SPONSOR_EXCLUSION_BUFFER_SEC), min(total_sec, en_s + SPONSOR_EXCLUSION_BUFFER_SEC))
                )
            elif pl.track_type == "video" and pl.track_index == 2 and pl.role not in ("pip_subject", "split_right"):
                soundbite_ranges.append((st_s, en_s))

        narration_clips = sorted(
            [p for p in plan.placements if p.track_type == "audio" and p.track_index == 1],
            key=lambda x: x.record_start_frame,
        )
        for ch_pl in narration_clips:
            if ch_pl.role == "sponsor_narration":
                continue
            en_s = float(frames_to_sec_rational(ch_pl.record_end_frame, fps_frac))
            prompt = f"Chapter {ch_pl.chapter_index:02d} evidentiary transition?"
            v3_ch = [
                p for p in plan.placements
                if p.track_type == "video" and p.track_index == 3 and p.chapter_index == ch_pl.chapter_index
            ]
            if v3_ch:
                last_p = v3_ch[-1].template_payload or {}
                prompt = str(
                    last_p.get("quote_text")
                    or last_p.get("excerpt_text")
                    or last_p.get("title")
                    or last_p.get("highlight_gold")
                    or prompt
                )[:96]
            sc, has_ol, reason = score_open_loop_tension(prompt, is_chapter_hinge=True, pause_sec=0.45)
            raw_candidates.append((en_s, ch_pl.chapter_index, 0.45, prompt, sc, has_ol, reason))

        v1_clips = sorted(
            [p for p in plan.placements if p.track_type == "video" and p.track_index == 1],
            key=lambda x: x.record_start_frame,
        )
        for v1 in v1_clips:
            en_s = float(frames_to_sec_rational(v1.record_end_frame, fps_frac))
            prompt = str(v1.note or f"Beat {v1.chapter_index:02d}.{v1.beat_index:02d}")[:96]
            sc, has_ol, reason = score_open_loop_tension(prompt, is_chapter_hinge=False, pause_sec=0.35)
            raw_candidates.append((en_s, v1.chapter_index, 0.35, prompt, sc, has_ol, reason))

        return planner._select_cadenced_midrolls(
            raw_candidates=raw_candidates,
            total_dur_sec=total_sec,
            sponsor_zones=sponsor_zones,
            soundbite_ranges=soundbite_ranges,
        )
