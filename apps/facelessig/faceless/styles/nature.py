from .base import StylePack

NATURE = StylePack(
    name="nature",
    description="Epic nature landscape — mountains, golden hour, vast scale",
    model="gpt-image-1",
    prompt_prefix=(
        "epic landscape photography, towering mountains, golden hour light, "
        "vast scale, dramatic clouds, awe-inspiring vista, national geographic style"
    ),
    prompt_suffix="ultra detailed, no text, no logo, no watermark",
    negative_prompt="urban, text, watermark, low quality, blurry",
    text_color="#FFFFFF",
    text_shadow="#000000",
    accent_color="#F4A300",
    suggested_templates=("headline_top", "bottom_subtitle"),
)
