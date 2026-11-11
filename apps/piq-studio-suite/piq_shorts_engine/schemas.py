"""
Typed Contracts for `piq-shorts-director` (`piq_shorts_engine/schemas.py`)
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List


@dataclass
class PeakSegmentSelection:
    source_chapter_index: int
    chapter_title: str
    virality_funnel_score: float
    start_offset_sec: float
    target_duration_sec: float
    audio_wav_path: str
    srt_path: str
    spoken_excerpt: str
    open_loop_related_hook: str


@dataclass
class VerticalBeatSpec:
    beat_index: int
    start_sec: float
    duration_sec: float
    visual_kind: str  # "vertical_archival" or "vertical_rostrum_exhibit"
    badge_kicker: str
    badge_headline: str
    source_clip_path: str = ""
    exhibit_fact: Dict = field(default_factory=dict)


@dataclass
class VerticalPostAuditResult:
    passed: bool
    width: int
    height: int
    fps: float
    duration_sec: float
    av_sync_diff_sec: float
    zero_freeze_windows: bool
    zero_audio_dropouts: bool
    safe_zone_respected: bool


@dataclass
class ShortBuildManifest:
    episode_slug: str
    desktop_short_dir: str
    short_mp4_path: str
    short_srt_path: str
    short_metadata_path: str
    selected_chapter: int
    virality_funnel_score: float
    total_vertical_cuts: int
    audit: VerticalPostAuditResult

    def to_dict(self) -> Dict:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path
