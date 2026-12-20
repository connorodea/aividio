"""Faceless niche scout (UPS-692, slice 1). See niches.py and docs/scout/README.md."""

from video_studio.scout.niches import (
    Evidence,
    ScoutError,
    ScoutNiche,
    ScoutReport,
    format_report_lines,
    load_evidence,
    run_scout,
    scout_niches,
)

__all__ = [
    "Evidence",
    "ScoutError",
    "ScoutNiche",
    "ScoutReport",
    "format_report_lines",
    "load_evidence",
    "run_scout",
    "scout_niches",
]
