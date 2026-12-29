from .base import TextTemplate

BOTTOM_SUBTITLE = TextTemplate(
    name="bottom_subtitle",
    description="Headline anchored to bottom third with subtitle below — works for cinematic shots.",
    headline_anchor="bottom",
    headline_size_ratio=0.072,
    headline_weight="bold",
    subtitle_size_ratio=0.034,
    subtitle_weight="regular",
    margin_ratio=0.07,
    line_spacing=1.08,
    overlay_alpha=140,
    overlay_band="bottom",
)
