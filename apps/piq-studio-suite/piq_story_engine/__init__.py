"""
PIQ Story Engine (v2) — 8-Source Investigative OSINT Harvester, 3-Tier Video Scrubber,
High-CPM Sponsor Auto-Slotter (`sponsor_read`), Showrunner Table-Read Auditor,
`piq_engine`-Compatible `.docx` Compiler, and 48kHz `-14 LUFS` Archival Soundbite Splicer.
"""
from .schemas import (
    BeatVisualDirective,
    BRollVideoWindow,
    ChapterBlueprint,
    ContradictionPair,
    DirectorBlueprint,
    EvidenceFact,
    EvidenceVault,
    SoundbiteLead,
    SoundbiteSplice,
    SponsorSlotSpec,
    VideoEvidenceLeads,
)
from .osint_harvester import PublicRecordOSINTHarvester
from .video_scrubber import ThreeTierVideoScrubber
from .cpm_script_auditor import CPMScriptAuditor, ScriptAuditReport
from .director_docx_compiler import DirectorDocxCompiler, verify_docx_with_piq_parser
from .soundbite_splicer import ArchivalSoundbiteSplicer
from .sponsor_slot_injector import SponsorSlotAutoSlotter

__all__ = [
    "EvidenceFact",
    "ContradictionPair",
    "EvidenceVault",
    "SoundbiteLead",
    "BRollVideoWindow",
    "VideoEvidenceLeads",
    "SponsorSlotSpec",
    "BeatVisualDirective",
    "SoundbiteSplice",
    "ChapterBlueprint",
    "DirectorBlueprint",
    "PublicRecordOSINTHarvester",
    "ThreeTierVideoScrubber",
    "CPMScriptAuditor",
    "ScriptAuditReport",
    "DirectorDocxCompiler",
    "verify_docx_with_piq_parser",
    "ArchivalSoundbiteSplicer",
    "SponsorSlotAutoSlotter",
]
