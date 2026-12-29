from .base import TextTemplate

EDITORIAL = TextTemplate(
    name="editorial",
    description=(
        "Centered editorial layout — small caps kicker, accent rule, "
        "bold headline, smooth full-image vignette. Pro IG-quote look."
    ),
    headline_anchor="center",
    headline_size_ratio=0.075,
    headline_weight="bold",
    subtitle_size_ratio=0.030,
    subtitle_weight="regular",
    margin_ratio=0.10,
    line_spacing=1.12,
    overlay_alpha=130,
    overlay_band="vignette",
    kicker_size_ratio=0.022,
    kicker_letter_spacing_em=0.35,
    accent_rule_width_ratio=0.08,
    accent_rule_height_px=2,
    handle_size_ratio=0.020,
    handle_letter_spacing_em=0.18,
    handle_position="bottom_center",
    handle_opacity=170,
    handle_margin_ratio=0.045,
)
