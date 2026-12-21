from .base import StylePack

RENAISSANCE = StylePack(
    name="renaissance",
    description="Classical Renaissance painting — chiaroscuro, oil on canvas",
    model="gpt-image-1",
    prompt_prefix=(
        "Renaissance oil painting, chiaroscuro lighting, classical composition, "
        "muted earth tones, baroque drama, fine brushwork, museum quality"
    ),
    prompt_suffix="painted by old masters, no text, no logo, no watermark",
    negative_prompt="modern, digital art, text, watermark, signature, photo",
    text_color="#F5E6D3",
    text_shadow="#1A1208",
    accent_color="#C9A46B",
    suggested_templates=("centered", "bottom_subtitle"),
)
