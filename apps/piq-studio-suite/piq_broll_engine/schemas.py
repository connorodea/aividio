"""
Typed JSON Contracts for `piq-broll-sourcer` (`piq_broll_engine/schemas.py`)
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class VisualSlotSpec:
    clip_id: str  # e.g. "ch01_b02"
    chapter_index: int
    beat_index: int
    required_duration_sec: float  # cut_dur + 0.60s safety margin (>= 6.0s)
    slot_role: str  # "archival_footage", "document_exhibit", "speaker_pip"
    search_query: str
    narrative_context: str
    v3_template: str = ""
    preferred_source_url: str = ""
    preferred_in_sec: float = 0.0
    preferred_out_sec: float = 0.0
    cited_fact_id: str = ""


@dataclass
class ArchivalVideoCandidate:
    candidate_id: str
    provider: str  # "internet_archive", "wikimedia_commons", "loc_gov", "nara_v2", "ytdlp_section", "pexels", "pixabay", "local_pool"
    title: str
    page_url: str
    download_url: str
    license_label: str = "Public Domain / Editorial Archival"
    start_sec: float = 0.0
    end_sec: float = 0.0
    relevance_score: float = 0.0
    tags: List[str] = field(default_factory=list)


@dataclass
class ExhibitDocumentSpec:
    exhibit_id: str
    kicker: str  # e.g. "SEC FORM 10-K // FOOTNOTE 19"
    document_title: str
    entity_name: str
    filing_date: str
    body_excerpt: str
    highlighted_quote_or_figure: str  # Swept in progressive #D99B38 amber highlight
    source_citation: str
    source_url: str = ""
    theme: str = "parchment"  # "parchment" (#F6F1E5) or "microfiche" (#171717)
    camera_style: str = "push_pan"  # "push_pan", "top_down_scan", "oblique_drift"


@dataclass
class VisualSlotAssignment:
    clip_id: str
    chapter: int
    beat: int
    path: str
    audit_json_path: str
    source_kind: str  # "archival_video" or "rostrum_exhibit"
    provider: str
    source_url: str
    dhash: str
    min_dist: int
    duration: float
    motion_score: float
    sharpness_score: float


@dataclass
class EpisodeBRollPlan:
    episode_slug: str
    total_chapters: int
    total_slots: int
    archival_video_slots: int
    rostrum_exhibit_slots: int
    assignments: List[VisualSlotAssignment] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path
