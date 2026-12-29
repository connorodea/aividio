from .base import StylePack

MINIMALIST = StylePack(
    name="minimalist",
    description="Minimalist abstract — solid colors, geometric shapes, lots of negative space",
    model="gpt-image-1",
    prompt_prefix=(
        "minimalist abstract composition, flat solid colors, simple geometric shapes, "
        "clean lines, generous negative space, swiss design, bauhaus inspired"
    ),
    prompt_suffix="no text, no logo, no watermark",
    negative_prompt="cluttered, busy, text, watermark, photorealistic, detailed",
    text_color="#111111",
    text_shadow="",
    accent_color="#FF4500",
    suggested_templates=("headline_top", "centered"),
)
