"""
Typed Contracts Between Wave 1 (`piq-researcher`), Wave 2 (`piq-scriptwriter`),
High-CPM Sponsor Auto-Slotting (`sponsor_read`), and Downstream `piq_engine` / `davinci-resolve-editor`.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class EvidenceFact:
    fact_id: str
    category: str
    entity: str
    date: str
    claim_or_finding: str
    exact_figure_or_quote: str
    source_title: str
    source_url: str
    high_cpm_vertical: str = "institutional_finance"


@dataclass
class ContradictionPair:
    pair_id: str
    public_speaker: str
    public_claim: str
    public_date: str
    public_source_url: str
    documented_reality: str
    documented_date: str
    documented_source_url: str


@dataclass
class EvidenceVault:
    episode_slug: str
    investigation_topic: str
    high_cpm_thesis_angle: str
    target_advertiser_verticals: List[str]
    competitor_blind_spots: List[str]
    facts: List[EvidenceFact]
    contradictions: List[ContradictionPair]

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "EvidenceVault":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            episode_slug=raw["episode_slug"],
            investigation_topic=raw["investigation_topic"],
            high_cpm_thesis_angle=raw["high_cpm_thesis_angle"],
            target_advertiser_verticals=raw.get("target_advertiser_verticals", []),
            competitor_blind_spots=raw.get("competitor_blind_spots", []),
            facts=[EvidenceFact(**f) for f in raw.get("facts", [])],
            contradictions=[ContradictionPair(**c) for c in raw.get("contradictions", [])],
        )


@dataclass
class SoundbiteLead:
    bite_id: str
    source_url: str
    video_title: str
    speaker: str
    speaker_role: str
    start_sec: float
    end_sec: float
    verbatim_quote: str
    receipt_score: float
    word_locked_whisper: bool = False
    contradicts_fact_id: Optional[str] = None


@dataclass
class BRollVideoWindow:
    window_id: str
    source_url: str
    video_title: str
    start_sec: float
    end_sec: float
    visual_description: str
    detected_onscreen_text: str = ""
    ocr_safe_zone_clean: bool = True
    suggested_chapter_theme: str = ""


@dataclass
class VideoEvidenceLeads:
    episode_slug: str
    videos_swept_tier1: int
    videos_whisper_locked_tier2: int
    videos_ocr_scrubbed_tier3: int
    soundbites: List[SoundbiteLead]
    broll_windows: List[BRollVideoWindow]

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "VideoEvidenceLeads":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            episode_slug=raw["episode_slug"],
            videos_swept_tier1=int(raw.get("videos_swept_tier1", 0)),
            videos_whisper_locked_tier2=int(raw.get("videos_whisper_locked_tier2", 0)),
            videos_ocr_scrubbed_tier3=int(raw.get("videos_ocr_scrubbed_tier3", 0)),
            soundbites=[SoundbiteLead(**s) for s in raw.get("soundbites", [])],
            broll_windows=[BRollVideoWindow(**w) for w in raw.get("broll_windows", [])],
        )


@dataclass
class SponsorSlotSpec:
    brand_name: str
    offer_headline: str
    offer_url: str
    promo_code: str = "PIQ"
    target_duration_sec: float = 75.0  # 60-90s high-CPM sponsor integration window
    insert_after_chapter: int = 3
    key_talking_points: List[str] = field(default_factory=list)


@dataclass
class BeatVisualDirective:
    beat_index: int
    est_duration_sec: float
    broll_description: str
    source_video_url: str = ""
    source_in_sec: float = 0.0
    source_out_sec: float = 0.0
    v3_template: str = "clean_broll_breather"
    v3_copy: Dict[str, str] = field(default_factory=dict)


@dataclass
class SoundbiteSplice:
    bite_id: str
    after_sentence_index: int
    speaker_label: str
    source_url: str
    start_sec: float
    end_sec: float
    verbatim_quote: str
    v3_stamp: str = "VERBATIM RECORD"


@dataclass
class ChapterBlueprint:
    chapter_index: int
    act_number: int
    chapter_title: str
    spoken_narration_paragraphs: List[str]
    cited_fact_ids: List[str]
    visual_beats: List[BeatVisualDirective]
    soundbite_splices: List[SoundbiteSplice] = field(default_factory=list)
    midroll_hinge_after_chapter: bool = False
    midroll_open_loop_question: str = ""
    organic_cta_included: bool = False
    is_sponsor_slot: bool = False
    sponsor_brand: str = ""
    sponsor_offer_url: str = ""


@dataclass
class DirectorBlueprint:
    episode_slug: str
    working_titles: List[str]
    high_cpm_thesis: str
    target_runtime_minutes: float
    chapters: List[ChapterBlueprint]
    sponsor_slot: Optional[SponsorSlotSpec] = None
    next_investigation_tease: str = ""

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "DirectorBlueprint":
        raw = json.loads(path.read_text(encoding="utf-8"))
        chapters: List[ChapterBlueprint] = []
        for ch in raw.get("chapters", []):
            beats = [BeatVisualDirective(**b) for b in ch.get("visual_beats", [])]
            splices = [SoundbiteSplice(**s) for s in ch.get("soundbite_splices", [])]
            chapters.append(
                ChapterBlueprint(
                    chapter_index=int(ch["chapter_index"]),
                    act_number=int(ch.get("act_number", 1)),
                    chapter_title=ch["chapter_title"],
                    spoken_narration_paragraphs=list(ch["spoken_narration_paragraphs"]),
                    cited_fact_ids=list(ch.get("cited_fact_ids", [])),
                    visual_beats=beats,
                    soundbite_splices=splices,
                    midroll_hinge_after_chapter=bool(ch.get("midroll_hinge_after_chapter", False)),
                    midroll_open_loop_question=ch.get("midroll_open_loop_question", ""),
                    organic_cta_included=bool(ch.get("organic_cta_included", False)),
                    is_sponsor_slot=bool(ch.get("is_sponsor_slot", False)),
                    sponsor_brand=str(ch.get("sponsor_brand", "")),
                    sponsor_offer_url=str(ch.get("sponsor_offer_url", "")),
                )
            )
        sp_raw = raw.get("sponsor_slot")
        sp_obj = SponsorSlotSpec(**sp_raw) if isinstance(sp_raw, dict) else None
        return cls(
            episode_slug=raw["episode_slug"],
            working_titles=list(raw.get("working_titles", [])),
            high_cpm_thesis=raw.get("high_cpm_thesis", ""),
            target_runtime_minutes=float(raw.get("target_runtime_minutes", 18.5)),
            chapters=chapters,
            sponsor_slot=sp_obj,
            next_investigation_tease=str(raw.get("next_investigation_tease", "")),
        )
