from .base import StylePack

DARK = StylePack(
    name="dark",
    description="Dark cinematic / sigma aesthetic — silhouettes, low key lighting, moody",
    model="gpt-image-1",
    prompt_prefix=(
        "dark cinematic composition, silhouette against dramatic backdrop, low key lighting, "
        "moody atmosphere, deep shadows, single rim light, monochrome with cool teal undertone"
    ),
    prompt_suffix="brooding, intense, no text, no logo, no watermark",
    negative_prompt="bright, cheerful, text, watermark, low quality",
    text_color="#FFFFFF",
    text_shadow="#000000",
    accent_color="#8B0000",
    suggested_templates=("headline_top", "bottom_subtitle"),
)
