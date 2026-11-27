from .base import StylePack

NEON = StylePack(
    name="neon",
    description="Cyberpunk neon — rain-soaked streets, neon signs, blade runner",
    model="gpt-image-1",
    prompt_prefix=(
        "cyberpunk neon city, rain-soaked street reflections, glowing neon signs, "
        "blade runner aesthetic, magenta and cyan glow, atmospheric haze, futuristic"
    ),
    prompt_suffix="cinematic, highly detailed, no text, no logo, no watermark",
    negative_prompt="daylight, rural, text, watermark, low quality",
    text_color="#FFFFFF",
    text_shadow="#FF00FF",
    accent_color="#00FFFF",
    suggested_templates=("headline_top", "centered"),
)
