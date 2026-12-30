from .base import TextTemplate

QUOTE_BLOCK = TextTemplate(
    name="quote_block",
    description="Centered quote with attribution line — classic motivational quote card.",
    headline_anchor="center",
    headline_size_ratio=0.065,
    headline_weight="bold",
    subtitle_size_ratio=0.030,
    subtitle_weight="regular",
    margin_ratio=0.10,
    line_spacing=1.15,
    overlay_alpha=160,
    overlay_band="full",
)
