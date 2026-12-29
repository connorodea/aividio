from .base import StylePack

RETRO = StylePack(
    name="retro",
    description="80s/90s VHS retro — chromatic aberration, scanlines, neon sunset",
    model="gpt-image-1",
    prompt_prefix=(
        "1980s retro aesthetic, VHS tape look, chromatic aberration, scanlines, "
        "synthwave neon sunset, palm trees silhouette, magenta and teal gradient"
    ),
    prompt_suffix="vaporwave, no text, no logo, no watermark",
    negative_prompt="modern, photorealistic, text, watermark, signature",
    text_color="#FFFFFF",
    text_shadow="#FF00AA",
    accent_color="#00F0FF",
    suggested_templates=("headline_top", "centered"),
)
