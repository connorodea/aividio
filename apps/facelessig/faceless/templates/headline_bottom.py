from .base import TextTemplate

HEADLINE_BOTTOM = TextTemplate(
    name="headline_bottom",
    description="Single bold line at the very bottom — minimalist caption format.",
    headline_anchor="bottom",
    headline_size_ratio=0.065,
    headline_weight="black",
    subtitle_size_ratio=0.030,
    subtitle_weight="regular",
    margin_ratio=0.05,
    line_spacing=1.0,
    overlay_alpha=100,
    overlay_band="bottom",
)
