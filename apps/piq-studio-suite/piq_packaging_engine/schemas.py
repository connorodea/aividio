"""
Typed Schemas for `piq-packaging-director` (`piq_packaging_engine/schemas.py`)
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List


@dataclass
class ThumbnailVariantSpec:
    variant_id: str        # "A", "B", or "C"
    archetype: str         # "dollar_anomaly", "named_contradiction", "minimal_exhibit"
    title_formula: str     # "system_failure" | "forensic_timeline" | "question_of_power"
    headline_text: str
    sub_kicker: str
    evidence_callout: str
    accent_hex: str = "#D99B38"


@dataclass
class TitleThumbnailPair:
    variant_id: str
    archetype: str
    youtube_title: str
    title_char_count: int
    thumbnail_filename: str
    thumbnail_bytes: int
    plate_source: str
    mobile_contrast_score: float
    bottom_right_timestamp_clear: bool
    center_80pct_focal_passed: bool = True
    title_formula: str = ""


@dataclass
class PackagingAuditReport:
    passed: bool
    green_icon_safe: bool
    chapters_valid_00_00: bool
    all_thumbnails_1080p_under_2mb: bool
    all_focal_points_in_center_80pct: bool
    information_gap_matrix_valid: bool
    title_diversity_score: float
    high_cpm_keyword_hits: int
    b2b_hnw_keyword_hits: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass
class PackagingBundleManifest:
    episode_slug: str
    winning_folder_title: str
    desktop_release_dir: str
    variants: List[TitleThumbnailPair]
    chapter_count: int
    preview_sheet_path: str
    audit: PackagingAuditReport
    localized_subtitle_locales: List[str] = field(default_factory=list)
    community_post_dir: str = ""
    newsletter_dispatch_md: str = ""

    def to_dict(self) -> Dict:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path
