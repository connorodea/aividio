"""
FCPXML 1.10 Multi-Track Exporter for DaVinci Resolve Studio 21.2+
Generates an offline-ready, conform-safe FCPXML 1.10 timeline with:
- Exact rational `fractions.Fraction` frame arithmetic (zero floating-point drift)
- Primary storyline (`V1_Spine_Broll`)
- Connected lanes: `V2` (Soundbites / PiP / Split-Screen), `V3` (Chromium ProRes 4444 overlays),
  and discrete Fairlight audio roles `A1_Narration`..`A5_Subtle_Foley`
- 5-Color DaVinci Resolve Studio 21.2 markers (`Blue`, `Yellow`, `Cyan`, `Purple`, `Green`)
  with exact `MM:SS` mid-roll & `+/-45s` sponsor exclusion notes
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import quote
from xml.dom import minidom
import xml.etree.ElementTree as ET

from .cpm_retention_planner import (
    FAIRLIGHT_AUDIO_ROLES,
    RESOLVE_21_2_MARKER_COLORS,
    SPONSOR_EXCLUSION_BUFFER_SEC,
    EditDecisionPlan,
    TrackClipPlacement,
    format_mmss,
    fps_to_fraction,
    frames_to_sec_rational,
)

AUDIO_TRACK_ROLES: Dict[int, str] = dict(FAIRLIGHT_AUDIO_ROLES)

_ROLE_ALIAS_MAP: Dict[str, Tuple[int, str]] = {
    "a1_narration": (1, "A1_Narration"),
    "narration": (1, "A1_Narration"),
    "sponsor_narration": (1, "A1_Narration"),
    "dialogue": (1, "A1_Narration"),
    "a2_archival_soundbites": (2, "A2_Archival_Soundbites"),
    "archival_soundbite": (2, "A2_Archival_Soundbites"),
    "soundbite": (2, "A2_Archival_Soundbites"),
    "a3_music_bed": (3, "A3_Music_Bed"),
    "score_bed": (3, "A3_Music_Bed"),
    "music_bed": (3, "A3_Music_Bed"),
    "music": (3, "A3_Music_Bed"),
    "a4_room_ambience": (4, "A4_Room_Ambience"),
    "room_ambience": (4, "A4_Room_Ambience"),
    "ambience": (4, "A4_Room_Ambience"),
    "a5_subtle_foley": (5, "A5_Subtle_Foley"),
    "sfx_hit": (5, "A5_Subtle_Foley"),
    "subtle_foley": (5, "A5_Subtle_Foley"),
    "foley": (5, "A5_Subtle_Foley"),
    "effects": (5, "A5_Subtle_Foley"),
}


def _path_to_file_uri(p_str: str) -> str:
    p = Path(p_str).resolve()
    return "file://" + quote(str(p), safe="/:")


def _frames_rational(frames: int, fps: int | float | str | Fraction = 30) -> str:
    f_int = int(frames)
    if f_int == 0:
        return "0s"
    sec_frac = Fraction(f_int, 1) / fps_to_fraction(fps)
    return f"{sec_frac.numerator}/{sec_frac.denominator}s"


def _frame_duration_rational(fps: int | float | str | Fraction = 30) -> str:
    fd = Fraction(1, 1) / fps_to_fraction(fps)
    return f"{fd.numerator}/{fd.denominator}s"


def _parse_resolution(resolution: str) -> Tuple[str, str]:
    raw = str(resolution or "1920x1080").lower().strip()
    if "x" in raw:
        w_s, h_s = raw.split("x", 1)
        if w_s.strip().isdigit() and h_s.strip().isdigit():
            return w_s.strip(), h_s.strip()
    return "1920", "1080"


def _normalize_marker_color(raw_color: str) -> str:
    cleaned = str(raw_color or "Blue").strip().capitalize()
    if cleaned in RESOLVE_21_2_MARKER_COLORS:
        return cleaned
    return "Blue"


def _resolve_audio_lane_and_role(conn: TrackClipPlacement) -> Tuple[int, str]:
    role_key = str(conn.role or "").strip().lower()
    if conn.track_index in AUDIO_TRACK_ROLES:
        # Preserve explicit Fairlight track index unless legacy 3-track role overrides
        if role_key == "score_bed" and conn.track_index == 2:
            return -3, "A3_Music_Bed"
        if role_key == "sfx_hit" and conn.track_index == 3:
            return -5, "A5_Subtle_Foley"
        return -int(conn.track_index), AUDIO_TRACK_ROLES[int(conn.track_index)]
    if role_key in _ROLE_ALIAS_MAP:
        t_idx, canonical = _ROLE_ALIAS_MAP[role_key]
        return -t_idx, canonical
    clamped = max(1, min(5, int(conn.track_index or 5)))
    return -clamped, AUDIO_TRACK_ROLES[clamped]


def build_resolve_21_2_markers(plan: EditDecisionPlan) -> List[Dict[str, Any]]:
    """
    Constructs deterministic 5-color Resolve 21.2 markers (`Blue`, `Yellow`, `Cyan`, `Purple`, `Green`)
    with rational-frame `MM:SS` notes for FCPXML 1.10 & Resolve timeline parity.
    """
    fps_frac = fps_to_fraction(plan.fps)
    total_sec = float(frames_to_sec_rational(plan.total_frames, fps_frac))
    markers: List[Dict[str, Any]] = []

    # 1. Yellow: YT_MIDROLL_SLOT High-CPM Open-Loop Ad Breaks (with MM:SS timecodes)
    for slot in plan.midroll_slots:
        slot_sec = frames_to_sec_rational(slot.timeline_frame, fps_frac)
        mmss = slot.mmss or format_mmss(slot_sec)
        markers.append(
            {
                "frame": max(0, int(slot.timeline_frame)),
                "duration": 1,
                "color": "Yellow",
                "is_chapter": False,
                "value": f"YT_MIDROLL_{slot.slot_index:02d} ({mmss})",
                "note": (
                    f"Color=Yellow | YT_MIDROLL_SLOT {mmss} ({slot.timecode}) | "
                    f"{slot.reason} | Open loop: {slot.open_loop_prompt}"
                ),
            }
        )

    # 2. Blue (Chapter Hinge) & Purple (Sponsor +/-45s Exclusion) + Cyan/Green retention markers
    sponsor_frames_seen: set[int] = set()
    for mk in plan.retention_markers:
        mk_frame = max(0, int(mk["frame"]))
        mk_dur = max(1, int(mk.get("duration", 1)))
        mk_name = str(mk.get("name", "Marker"))
        mk_note = str(mk.get("note", ""))
        raw_col = str(mk.get("color", "Blue"))
        is_sponsor = (
            raw_col.lower() == "purple"
            or "[sponsor]" in mk_name.lower()
            or "sponsor" in mk_note.lower()
        )
        color = "Purple" if is_sponsor else _normalize_marker_color(raw_col)
        mmss = format_mmss(frames_to_sec_rational(mk_frame, fps_frac))
        if color == "Purple":
            sponsor_frames_seen.add(mk_frame)
            st_s = float(frames_to_sec_rational(mk_frame, fps_frac))
            en_s = float(frames_to_sec_rational(mk_frame + mk_dur, fps_frac))
            excl_st = format_mmss(max(0.0, st_s - SPONSOR_EXCLUSION_BUFFER_SEC))
            excl_en = format_mmss(min(total_sec, en_s + SPONSOR_EXCLUSION_BUFFER_SEC))
            if "+/-45s" not in mk_note:
                mk_note = f"{mk_note} | +/-45s Mid-Roll Exclusion [{excl_st}-{excl_en}]".strip(" |")
        elif mmss not in mk_note:
            mk_note = f"{mk_note} @ {mmss}".strip()

        is_ch = mk_name.upper().startswith("CH ") or "chapter" in mk_note.lower()
        markers.append(
            {
                "frame": mk_frame,
                "duration": mk_dur,
                "color": color,
                "is_chapter": is_ch and color == "Blue",
                "value": mk_name,
                "note": f"Color={color} | {mk_note}",
            }
        )

    # 3. Purple fallback for sponsor placements not already in retention_markers,
    #    Green for V2 Archival Soundbite Anchors, and Cyan for V3 Primary Source Citations / Exhibits
    for pl in plan.placements:
        pl_frame = max(0, int(pl.record_start_frame))
        pl_dur = max(1, int(pl.record_end_frame - pl.record_start_frame))
        pl_mmss = format_mmss(frames_to_sec_rational(pl_frame, fps_frac))

        if (
            pl.role == "sponsor_narration"
            or pl.template_name in ("sponsor_lower_third", "sponsor_disclosure_card")
        ) and pl_frame not in sponsor_frames_seen:
            sponsor_frames_seen.add(pl_frame)
            st_s = float(frames_to_sec_rational(pl_frame, fps_frac))
            en_s = float(frames_to_sec_rational(pl_frame + pl_dur, fps_frac))
            excl_st = format_mmss(max(0.0, st_s - SPONSOR_EXCLUSION_BUFFER_SEC))
            excl_en = format_mmss(min(total_sec, en_s + SPONSOR_EXCLUSION_BUFFER_SEC))
            markers.append(
                {
                    "frame": pl_frame,
                    "duration": pl_dur,
                    "color": "Purple",
                    "is_chapter": False,
                    "value": f"SPONSOR_SLOT ({pl_mmss})",
                    "note": f"Color=Purple | Native Sponsor Slot @ {pl_mmss} | +/-45s Mid-Roll Exclusion [{excl_st}-{excl_en}]",
                }
            )
        elif pl.track_type == "video" and pl.track_index == 2 and pl.role not in ("pip_subject", "split_right"):
            markers.append(
                {
                    "frame": pl_frame,
                    "duration": pl_dur,
                    "color": "Green",
                    "is_chapter": False,
                    "value": f"SOUNDBITE_{pl.clip_id} ({pl_mmss})"[:64],
                    "note": f"Color=Green | Archival Soundbite Anchor @ {pl_mmss} | {pl.note or pl.role}",
                }
            )
        elif pl.track_type == "video" and pl.track_index == 3:
            tpl = (pl.template_name or pl.role or "").lower()
            if tpl and tpl not in ("end_screen_funnel", "chapter_end_card", "sponsor_lower_third", "sponsor_disclosure_card"):
                markers.append(
                    {
                        "frame": pl_frame,
                        "duration": 1,
                        "color": "Cyan",
                        "is_chapter": False,
                        "value": f"CITATION_{pl.clip_id} ({pl_mmss})"[:64],
                        "note": f"Color=Cyan | Primary Source Citation / Verbatim Exhibit @ {pl_mmss} | {pl.template_name or pl.role}",
                    }
                )

    return markers


def export_fcpxml_1_10(plan: EditDecisionPlan, out_fcpxml: Path) -> Path:
    out_fcpxml.parent.mkdir(parents=True, exist_ok=True)
    fps_frac = fps_to_fraction(plan.fps)
    nominal_fps = max(1, int(round(float(fps_frac))))
    width_s, height_s = _parse_resolution(plan.resolution)

    fcpxml = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(fcpxml, "resources")

    fmt_id = "r1"
    ET.SubElement(
        resources,
        "format",
        id=fmt_id,
        name=f"FFVideoFormat{height_s}p{nominal_fps}",
        frameDuration=_frame_duration_rational(fps_frac),
        width=width_s,
        height=height_s,
        colorSpace="1-1-1 (Rec. 709)",
    )

    asset_map: Dict[str, str] = {}
    next_res_idx = 2
    max_end_by_path: Dict[str, int] = {}
    for pl in plan.placements:
        dur_f = max(1, int(pl.source_end_frame) - int(pl.source_start_frame))
        max_end_by_path[pl.media_path] = max(
            max_end_by_path.get(pl.media_path, 0),
            int(pl.source_end_frame),
            dur_f,
        )

    for pl in plan.placements:
        if not pl.media_path or pl.media_path in asset_map:
            continue
        r_id = f"r{next_res_idx}"
        next_res_idx += 1
        asset_map[pl.media_path] = r_id

        is_audio = pl.track_type == "audio"
        asset_attrs = {
            "id": r_id,
            "name": Path(pl.media_path).stem,
            "start": "0s",
            "duration": _frames_rational(max(nominal_fps * 10, max_end_by_path[pl.media_path]), fps_frac),
            "hasVideo": "0" if is_audio else "1",
            "hasAudio": "1" if is_audio else "0",
        }
        if not is_audio:
            asset_attrs["format"] = fmt_id
        else:
            asset_attrs["audioSources"] = "1"
            asset_attrs["audioChannels"] = "2"
            asset_attrs["audioRate"] = "48000"

        asset_el = ET.SubElement(resources, "asset", **asset_attrs)
        ET.SubElement(
            asset_el,
            "media-rep",
            kind="original-media",
            src=_path_to_file_uri(pl.media_path),
        )

    library = ET.SubElement(fcpxml, "library")
    event = ET.SubElement(library, "event", name=f"PIQ_{plan.episode_stem}")
    project = ET.SubElement(event, "project", name=plan.project_name)
    sequence = ET.SubElement(
        project,
        "sequence",
        format=fmt_id,
        duration=_frames_rational(plan.total_frames, fps_frac),
        tcStart="0s",
        tcFormat="NDF",
        audioLayout="stereo",
        audioRate="48k",
    )
    spine = ET.SubElement(sequence, "spine")

    v1_clips = sorted(
        [p for p in plan.placements if p.track_type == "video" and p.track_index == 1 and p.media_path in asset_map],
        key=lambda x: x.record_start_frame,
    )
    upper_and_audio = [
        p for p in plan.placements if not (p.track_type == "video" and p.track_index == 1)
    ]

    v1_hosts: List[Tuple[ET.Element, int, int, int]] = []
    if not v1_clips:
        gap_el = ET.SubElement(
            spine,
            "gap",
            name="MasterGap",
            offset="0s",
            start="0s",
            duration=_frames_rational(max(1, plan.total_frames), fps_frac),
        )
        v1_hosts.append((gap_el, 0, max(1, int(plan.total_frames)), 0))
    else:
        for v1 in v1_clips:
            dur_f = max(1, int(v1.record_end_frame) - int(v1.record_start_frame))
            v1_el = ET.SubElement(
                spine,
                "asset-clip",
                name=v1.clip_id,
                ref=asset_map[v1.media_path],
                offset=_frames_rational(v1.record_start_frame, fps_frac),
                start=_frames_rational(v1.source_start_frame, fps_frac),
                duration=_frames_rational(dur_f, fps_frac),
                format=fmt_id,
            )
            v1_hosts.append((v1_el, int(v1.record_start_frame), int(v1.record_end_frame), int(v1.source_start_frame)))

    def _select_host(tl_frame: int) -> Tuple[ET.Element, int, int]:
        for h_el, h_rec_st, h_rec_en, h_src_st in v1_hosts:
            if h_rec_st <= tl_frame < h_rec_en:
                return h_el, h_rec_st, h_src_st
        last_el, last_rec_st, _last_rec_en, last_src_st = v1_hosts[-1]
        return last_el, last_rec_st, last_src_st

    for conn in upper_and_audio:
        if conn.media_path not in asset_map:
            continue
        c_dur = max(1, int(conn.record_end_frame) - int(conn.record_start_frame))
        host_el, host_rec_st, host_src_st = _select_host(int(conn.record_start_frame))
        local_offset_f = host_src_st + (int(conn.record_start_frame) - host_rec_st)

        if conn.track_type == "audio":
            lane, audio_role = _resolve_audio_lane_and_role(conn)
        else:
            lane = int(conn.track_index)
            audio_role = ""

        attrs = {
            "name": conn.clip_id,
            "lane": str(lane),
            "offset": _frames_rational(local_offset_f, fps_frac),
            "ref": asset_map[conn.media_path],
            "start": _frames_rational(conn.source_start_frame, fps_frac),
            "duration": _frames_rational(c_dur, fps_frac),
        }
        if conn.track_type == "audio":
            attrs["audioRole"] = audio_role
        else:
            attrs["format"] = fmt_id
        c_el = ET.SubElement(host_el, "asset-clip", **attrs)

        if conn.track_type == "audio" and audio_role == "A3_Music_Bed" and conn.role == "raw_music_bed":
            ET.SubElement(c_el, "adjust-volume", amount="-12dB")

    for mk in build_resolve_21_2_markers(plan):
        mk_frame = int(mk["frame"])
        host_el, host_rec_st, host_src_st = _select_host(mk_frame)
        local_mk_f = host_src_st + max(0, mk_frame - host_rec_st)
        if mk.get("is_chapter"):
            ET.SubElement(
                host_el,
                "chapter-marker",
                start=_frames_rational(local_mk_f, fps_frac),
                duration=_frames_rational(1, fps_frac),
                value=str(mk["value"]),
            )
        ET.SubElement(
            host_el,
            "marker",
            start=_frames_rational(local_mk_f, fps_frac),
            duration=_frames_rational(max(1, int(mk["duration"])), fps_frac),
            value=str(mk["value"]),
            note=str(mk["note"]),
        )

    rough_xml = ET.tostring(fcpxml, encoding="utf-8")
    pretty_xml = minidom.parseString(rough_xml).toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
    lines = pretty_xml.splitlines()
    if lines and lines[0].startswith("<?xml"):
        lines.insert(1, "<!DOCTYPE fcpxml>")
    out_fcpxml.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_fcpxml
