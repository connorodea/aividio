"""Tests for G91: legacy caption presets (41), niche map (20), aliases, custom overrides, and Montserrat fonts."""

from __future__ import annotations

import pytest
from PIL import Image, ImageFont

from video_studio import caption_presets as cp
from video_studio import caption_styles as cs
from video_studio.caption_pipeline import CaptionOptions
from video_studio.channels import ChannelConfig
from video_studio.edit_ops import Word


def _words(text: str, step: int = 300) -> list[Word]:
    return [Word(t, i * step, i * step + step - 20) for i, t in enumerate(text.split())]


def test_exactly_41_legacy_presets_and_20_niche_mappings():
    assert len(cp.LEGACY_CAPTION_PRESETS) == 41
    assert len(cp.NICHE_CAPTION_MAP) == 20
    summary = cp.list_legacy_caption_presets()
    assert len(summary) == 41
    assert all({"name", "id", "display_name", "studio_animation", "caption_style"} <= set(r) for r in summary)


@pytest.mark.parametrize("niche,target", sorted(cp.NICHE_CAPTION_MAP.items()))
def test_every_niche_maps_to_real_preset(niche: str, target: str):
    assert target in cp.LEGACY_CAPTION_PRESETS
    spec = cp.resolve_niche_caption_style(niche)
    assert isinstance(spec, cs.CaptionStyleSpec)


@pytest.mark.parametrize(
    ("alias", "expected_preset"),
    [
        ("finance", "finance_serious"),
        ("tech", "neon_glow"),
        ("tech_modern", "neon_glow"),
        ("meditation", "meditation_calm"),
        ("bold_centered", "outline_bold"),
        ("tiktok", "tiktok_viral"),
        ("subtitle_bottom", "minimal_white"),
        ("subtitle_bottom_left", "podcast_clean"),
        ("shorts", "shorts_energy"),
    ],
)
def test_required_aliases_resolve_accurately(alias: str, expected_preset: str):
    preset = cp.get_legacy_preset(alias)
    assert preset.name == expected_preset
    spec = cs.get_style(alias)
    assert spec.id == preset.slug


def test_native_studio_styles_keep_precedence():
    for native_id in ("pop", "highlight", "hormozi", "documentary", "typewriter"):
        assert cs.get_style(native_id) == cs.STYLES[native_id]


def test_unknown_caption_style_raises_keyerror():
    with pytest.raises(KeyError, match="pop"):
        cs.get_style("not_a_real_style_at_all")
    assert not cp.is_known_caption_style("not_a_real_style_at_all")


def test_auto_resolution_uses_niche_and_falls_back():
    fin = cp.resolve_caption_style("auto", niche="finance")
    assert fin.id == "finance-serious"
    med = cp.resolve_caption_style("auto", niche="spirituality")
    assert med.id == "meditation-calm"
    fallback = cp.resolve_caption_style("auto", niche="underwater-basket-weaving")
    assert fallback.id == "outline-bold"


@pytest.mark.parametrize("preset_name", sorted(cp.LEGACY_CAPTION_PRESETS))
def test_every_legacy_preset_draws_inside_portrait_and_landscape_safe_zone(preset_name: str):
    spec = cp.LEGACY_CAPTION_PRESETS[preset_name].to_style_spec()
    page = cs.Page(tuple(_words("make more money fast")), 0, 1200)

    for width, height in ((1080, 1920), (1920, 1080)):
        img = cs.draw_page(Image.new("RGBA", (width, height)), page, spec, 700, width, height)
        box = img.getchannel("A").getbbox()
        assert box is not None, f"{preset_name} drew nothing at {width}x{height}"
        assert box[0] >= 0 and box[2] <= width
        assert box[1] >= cs.SAFE_TOP * height and box[3] <= cs.SAFE_BOTTOM * height


def test_create_custom_caption_style_does_not_mutate_base():
    orig = cs.get_style("hormozi")
    custom = cp.create_custom_caption_style(
        "My Custom Style",
        base="hormozi",
        primary_color="#F0F0F0",
        outline_color="#112233",
        highlight_colors=["#00FFAA"],
        words_per_line=4,
        position="bottom",
    )
    assert custom.id == "my-custom-style"
    assert custom.caption_style.text_color == "#F0F0F0"
    assert custom.caption_style.stroke_color == "#112233"
    assert custom.accent_color == "#00FFAA"
    assert custom.words_per_page == 4
    assert custom.position == "lower"
    # Base unchanged
    assert cs.get_style("hormozi") == orig


def test_create_custom_caption_style_rejects_bad_color_and_unknown_field():
    with pytest.raises(ValueError, match="hex color"):
        cp.create_custom_caption_style("bad", base="pop", text_color="not-a-color")
    with pytest.raises(ValueError, match="unknown caption style override"):
        cp.create_custom_caption_style("bad", base="pop", bogus_field=123)


def test_caption_options_and_channel_config_accept_legacy_styles():
    opts = CaptionOptions(style="bold_centered")
    assert opts.style == "bold_centered"
    cfg = ChannelConfig(caption_style="tiktok_viral")
    assert cfg.caption_style == "tiktok_viral"


def test_bundled_montserrat_fonts_load_and_have_ofl_license():
    assert cp.MONTSERRAT_BOLD_PATH.is_file()
    assert cp.MONTSERRAT_SEMIBOLD_PATH.is_file()
    assert cp.MONTSERRAT_LICENSE_PATH.is_file()
    assert "SIL OPEN FONT LICENSE Version 1.1" in cp.MONTSERRAT_LICENSE_PATH.read_text(encoding="utf-8")
    assert cp.resolve_bundled_font_path("Montserrat-Bold") == cp.MONTSERRAT_BOLD_PATH
    assert cp.resolve_bundled_font_path("Montserrat-SemiBold") == cp.MONTSERRAT_SEMIBOLD_PATH
    assert cp.resolve_bundled_font_path("Unknown Font") == cs.FONT_PATH

    for p in (cp.MONTSERRAT_BOLD_PATH, cp.MONTSERRAT_SEMIBOLD_PATH):
        font = ImageFont.truetype(str(p), 48)
        assert font.getlength("Hello 123") > 0
