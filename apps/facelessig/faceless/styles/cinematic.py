from .base import StylePack

CINEMATIC = StylePack(
    name="cinematic",
    description="Cinematic photo — moody lighting, anamorphic lens, film grain",
    model="gpt-image-1",
    prompt_prefix=(
        "cinematic photograph, moody dramatic lighting, anamorphic lens, shallow depth of field, "
        "filmic color grade, subtle film grain, 35mm, high contrast"
    ),
    prompt_suffix="ultra detailed, no text, no logo, no watermark",
    negative_prompt="cartoon, illustration, text, watermark, signature, low quality",
    text_color="#FFFFFF",
    text_shadow="#000000",
    accent_color="#E5C07B",
    suggested_templates=("headline_top", "bottom_subtitle"),
)
