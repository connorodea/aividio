from .base import TextTemplate

CENTERED = TextTemplate(
    name="centered",
    description="Centered quote across the middle, balanced composition.",
    headline_anchor="center",
    headline_size_ratio=0.075,
    headline_weight="bold",
    subtitle_size_ratio=0.034,
    subtitle_weight="regular",
    margin_ratio=0.09,
    line_spacing=1.10,
    overlay_alpha=110,
    overlay_band="full",
)
