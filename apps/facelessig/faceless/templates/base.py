from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Anchor = Literal["top", "center", "bottom"]
OverlayBand = Literal["none", "top", "bottom", "full", "vignette"]
HandlePosition = Literal["bottom_center", "bottom_left", "bottom_right"]


@dataclass(frozen=True)
class TextTemplate:
    """How quote text is composed onto a generated background."""

    name: str
    description: str
    headline_anchor: Anchor
    headline_size_ratio: float  # fraction of image width per em
    headline_weight: Literal["regular", "bold", "black"]
    subtitle_size_ratio: float
    subtitle_weight: Literal["regular", "bold"]
    margin_ratio: float  # padding from edge as fraction of image width
    line_spacing: float
    overlay_alpha: int  # 0–255, peak alpha for the overlay
    overlay_band: OverlayBand
    # Editorial extras — all default to "off" so older templates are unaffected.
    kicker_size_ratio: float = 0.0  # 0 = no kicker label
    kicker_letter_spacing_em: float = 0.0  # tracking, as fraction of font size
    accent_rule_width_ratio: float = 0.0  # 0 = no accent rule under kicker
    accent_rule_height_px: int = 2
    # Handle / watermark.
    handle_size_ratio: float = 0.0  # 0 = no handle (watermark off for this template)
    handle_letter_spacing_em: float = 0.0
    handle_position: HandlePosition = "bottom_center"
    handle_opacity: int = 180  # 0–255; ~70% gives clean watermark feel
    handle_margin_ratio: float = 0.05  # distance from the chosen edge


HEADLINE_PREVIEW = "Accept the reality\nthat these things\nhappened."
SUBTITLE_PREVIEW = "But do not let them cloud and poison your energy"
