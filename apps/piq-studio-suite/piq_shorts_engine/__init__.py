"""
PIQ Post-Render `9:16` (`1080x1920`) YouTube Shorts Engine (`piq_shorts_engine`)

Follows every ***Power in Question*** broadcast gate while engineering high-authority
vertical Shorts that funnel viewers into the 16-22 minute high-CPM feature:
1. Peak Segment Selector (`peak_segment_selector.py`): Scores rendered chapters by dollar-figure,
   contradiction, and cold-open hook density, trims dead pauses into a tight `42-56s` `48kHz` `-14 LUFS`
   master mixed with a procedural `-24 dBFS` dark pulse bed, and exports standalone `.srt` +
   Related-Video funnel copy.
2. Vertical `9:16` Smart Reframer & Native Vertical 3D Rostrum Exhibits (`vertical_reframer_and_exhibits.py`):
   EMA-smoothed Haar face/salience `1080x1920` reframing + native `1440x2560 -> 1080x1920` Lanczos4
   rostrum filings + understated safe-zone editorial source pills (ZERO oversized burned-in subtitles,
   ZERO `PIL.ImageDraw`, ZERO FFmpeg `zoompan`).
3. Vertical Assembler, DaVinci Resolve 21.1+ `9:16` Timeline Builder & Blocking `VerticalPostAuditGate`
   (`shorts_assembler_and_audit.py`): Delivers verified `<Title> - YouTube Short 9x16.mp4` directly into
   `~/Desktop/<Winning Video Title>/short/`.
"""
from .schemas import (
    PeakSegmentSelection,
    ShortBuildManifest,
    VerticalBeatSpec,
    VerticalPostAuditResult,
)
from .peak_segment_selector import PeakSegmentSelector
from .vertical_reframer_and_exhibits import (
    SHORTS_SAFE_ZONE,
    VerticalReframerAndExhibitEngine,
    assert_zero_imagedraw_and_subtitle_bloat,
)
from .shorts_assembler_and_audit import ShortsAssemblerAndAuditor, VerticalPostAuditGate

__all__ = [
    "PeakSegmentSelection",
    "VerticalBeatSpec",
    "VerticalPostAuditResult",
    "ShortBuildManifest",
    "PeakSegmentSelector",
    "SHORTS_SAFE_ZONE",
    "VerticalReframerAndExhibitEngine",
    "assert_zero_imagedraw_and_subtitle_bloat",
    "ShortsAssemblerAndAuditor",
    "VerticalPostAuditGate",
]
