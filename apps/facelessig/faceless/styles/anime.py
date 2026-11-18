from .base import StylePack

ANIME = StylePack(
    name="anime",
    description="Shonen / 90s anime aesthetic — dramatic poses, cel-shaded, vibrant skies",
    model="gpt-image-1",
    prompt_prefix=(
        "anime illustration, 90s shonen anime style, cel-shaded, dramatic dynamic pose, "
        "vibrant blue sky background, dust and motion lines, hand-drawn, detailed lineart"
    ),
    prompt_suffix="masterpiece, high detail, no text, no logo, no watermark",
    negative_prompt="3d, photorealistic, blurry, low quality, text, watermark, signature",
    text_color="#FFFFFF",
    text_shadow="#000000",
    accent_color="#FFD700",
    suggested_templates=("headline_top", "centered"),
)
