"""
FCPXML 1.10 Multi-Track Exporter for DaVinci Resolve Studio
Generates an offline-ready, conform-safe FCPXML 1.10 timeline containing:
- Primary storyline (V1 B-roll spine)
- Connected lanes: V2 (PiP / Split-Screen), V3 (ProRes 4444 overlays),
  A1 (-14 LUFS Narration), A2 (Score Bed), A3 (Tactile SFX)
- Chapter & YouTube Mid-Roll Ad-Break markers

Allows 1-click import (File > Import > Timeline...) or programmatic
media_pool.ImportTimelineFromFile() even if staging ran while Resolve was closed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict
from urllib.parse import quote
import xml.etree.ElementTree as ET
from xml.dom import minidom

from .cpm_retention_planner import EditDecisionPlan


def _path_to_file_uri(p_str: str) -> str:
    p = Path(p_str).resolve()
    return "file://" + quote(str(p), safe="/:")


def _frames_rational(frames: int, fps: int = 30) -> str:
    if frames == 0:
        return "0s"
    return f"{frames * 100}/{fps * 100}s"


def export_fcpxml_1_10(plan: EditDecisionPlan, out_fcpxml: Path) -> Path:
    out_fcpxml.parent.mkdir(parents=True, exist_ok=True)
    fps = plan.fps

    fcpxml = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(fcpxml, "resources")

    fmt_id = "r1"
    ET.SubElement(
        resources,
        "format",
        id=fmt_id,
        name=f"FFVideoFormat1080p{fps}",
        frameDuration=f"100/{fps * 100}s",
        width="1920",
        height="1080",
        colorSpace="1-1-1 (Rec. 709)",
    )

    asset_map: Dict[str, str] = {}
    next_res_idx = 2
    max_end_by_path: Dict[str, int] = {}
    for pl in plan.placements:
        dur_f = max(1, pl.source_end_frame - pl.source_start_frame)
        max_end_by_path[pl.media_path] = max(max_end_by_path.get(pl.media_path, 0), pl.source_end_frame, dur_f)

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
            "duration": _frames_rational(max(fps * 10, max_end_by_path[pl.media_path]), fps),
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
        duration=_frames_rational(plan.total_frames, fps),
        tcStart="0s",
        tcFormat="NDF",
        audioLayout="stereo",
        audioRate="48k",
    )
    spine = ET.SubElement(sequence, "spine")

    v1_clips = sorted(
        [p for p in plan.placements if p.track_type == "video" and p.track_index == 1],
        key=lambda x: x.record_start_frame,
    )
    upper_and_audio = [
        p for p in plan.placements if not (p.track_type == "video" and p.track_index == 1)
    ]

    if not v1_clips:
        ET.SubElement(spine, "gap", name="MasterGap", offset="0s", start="0s", duration=_frames_rational(plan.total_frames, fps))
    else:
        for idx, v1 in enumerate(v1_clips):
            dur_f = max(1, v1.record_end_frame - v1.record_start_frame)
            v1_el = ET.SubElement(
                spine,
                "asset-clip",
                name=v1.clip_id,
                ref=asset_map[v1.media_path],
                offset=_frames_rational(v1.record_start_frame, fps),
                start=_frames_rational(v1.source_start_frame, fps),
                duration=_frames_rational(dur_f, fps),
                format=fmt_id,
            )

            # Attach connected clips & markers to the first V1 spine clip so timeline offsets remain exact
            if idx == 0:
                for conn in upper_and_audio:
                    if conn.media_path not in asset_map:
                        continue
                    c_dur = max(1, conn.record_end_frame - conn.record_start_frame)
                    lane = conn.track_index if conn.track_type == "video" else -conn.track_index
                    role = (
                        "dialogue"
                        if (conn.track_type == "audio" and conn.track_index == 1)
                        else ("music" if (conn.track_type == "audio" and conn.track_index == 2) else ("effects" if conn.track_type == "audio" else "video"))
                    )
                    attrs = {
                        "name": conn.clip_id,
                        "lane": str(lane),
                        "offset": _frames_rational(conn.record_start_frame, fps),
                        "ref": asset_map[conn.media_path],
                        "start": _frames_rational(conn.source_start_frame, fps),
                        "duration": _frames_rational(c_dur, fps),
                    }
                    if conn.track_type == "audio":
                        attrs["audioRole"] = role
                    else:
                        attrs["format"] = fmt_id
                    c_el = ET.SubElement(v1_el, "asset-clip", **attrs)

                    if conn.track_type == "audio" and conn.track_index == 2:
                        ET.SubElement(c_el, "adjust-volume", amount="-12dB")

                # Add Mid-Roll & Retention Markers
                for slot in plan.midroll_slots:
                    ET.SubElement(
                        v1_el,
                        "marker",
                        start=_frames_rational(slot.timeline_frame, fps),
                        duration=_frames_rational(1, fps),
                        value=f"YT_MIDROLL_{slot.slot_index:02d} ({slot.timecode})",
                        note=f"{slot.reason} | Open loop: {slot.open_loop_prompt}",
                    )
                for mk in plan.retention_markers:
                    ET.SubElement(
                        v1_el,
                        "chapter-marker",
                        start=_frames_rational(int(mk["frame"]), fps),
                        duration=_frames_rational(1, fps),
                        value=mk["name"],
                    )

    rough_xml = ET.tostring(fcpxml, encoding="utf-8")
    pretty_xml = minidom.parseString(rough_xml).toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
    # Insert standard FCPXML DOCTYPE after XML declaration
    lines = pretty_xml.splitlines()
    if lines and lines[0].startswith("<?xml"):
        lines.insert(1, "<!DOCTYPE fcpxml>")
    out_fcpxml.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_fcpxml
