"""
PIQ Archival B-Roll & Visual Exhibit Hunter Engine (`piq_broll_engine`)
"""
from .schemas import (
    ArchivalVideoCandidate,
    EpisodeBRollPlan,
    ExhibitDocumentSpec,
    VisualSlotAssignment,
    VisualSlotSpec,
)
from .archival_vault_index import SharedArchivalVault, VaultClipEntry, get_default_archival_vault_dir
from .archive_video_harvester import MultiArchiveVideoHarvester
from .visual_exhibit_animator import VisualExhibitAnimator, assert_zero_imagedraw_in_package
from .shot_slicer_and_auditor import AdaptiveShotSlicerAndAuditor, run_ocr_canary
from .semantic_slot_matcher import SemanticStage2Populator

__all__ = [
    "VisualSlotSpec",
    "ArchivalVideoCandidate",
    "ExhibitDocumentSpec",
    "VisualSlotAssignment",
    "EpisodeBRollPlan",
    "SharedArchivalVault",
    "VaultClipEntry",
    "get_default_archival_vault_dir",
    "MultiArchiveVideoHarvester",
    "VisualExhibitAnimator",
    "assert_zero_imagedraw_in_package",
    "AdaptiveShotSlicerAndAuditor",
    "run_ocr_canary",
    "SemanticStage2Populator",
]
