from .base import TextTemplate

HEADLINE_TOP = TextTemplate(
    name="headline_top",
    description="Bold headline anchored to top, optional subtitle beneath. Mirrors the IG meme format.",
    headline_anchor="top",
    headline_size_ratio=0.085,
    headline_weight="bold",
    subtitle_size_ratio=0.038,
    subtitle_weight="regular",
    margin_ratio=0.06,
    line_spacing=1.05,
    overlay_alpha=70,
    overlay_band="top",
)
