"""Tests for G87 (section templates), G88 (video templates & whole-video styles), and G89 (Coin Financials)."""

from __future__ import annotations

import pytest
from PIL import Image

from video_studio import caption_styles as cs
from video_studio import section_templates as st
from video_studio import video_style_presets as vsp
from video_studio import visual_styles as vs
from video_studio.channels import ChannelConfig
from video_studio.edit_ops import Word

# ── G87: Section templates ──────────────────────────────────────────────────


def test_seven_section_templates_exist_and_roundtrip():
    expected = {
        "listicle_dark",
        "educational_clean",
        "storytelling_cinematic",
        "shorts_viral",
        "meditation_calm",
        "finance_serious",
        "tech_modern",
    }
    assert set(st.SECTION_TEMPLATES) == expected
    summaries = st.list_section_templates()
    assert {s["name"] for s in summaries} == expected
    for name in expected:
        tmpl = st.get_section_template(name.replace("_", "-"))
        assert tmpl.name == name
        assert tmpl.total_min_duration_s <= tmpl.total_max_duration_s
        restored = st.SectionTemplate.from_dict(tmpl.to_dict())
        assert restored == tmpl


def test_allocate_section_durations_respects_bounds():
    tmpl = st.get_section_template("shorts_viral")
    alloc_low = st.allocate_section_durations(tmpl, target_duration_s=1.0)
    assert sum(a.duration_s for a in alloc_low) == pytest.approx(tmpl.total_min_duration_s)
    alloc_high = st.allocate_section_durations(tmpl, target_duration_s=999.0)
    assert sum(a.duration_s for a in alloc_high) == pytest.approx(tmpl.total_max_duration_s)
    alloc_mid = st.allocate_section_durations(tmpl, target_duration_s=45.0)
    for sec in alloc_mid:
        assert sec.min_duration_s <= sec.duration_s <= sec.max_duration_s


def test_validate_sections_against_template_catches_order_count_and_bounds():
    tmpl = st.get_section_template("shorts_viral")
    valid_sections = [
        {"section_type": s.section_type, "duration_s": s.duration_s}
        for s in st.allocate_section_durations(tmpl)
    ]
    assert st.validate_sections_against_template(tmpl, valid_sections) == []

    bad_sections = [
        {"section_type": "cta", "duration_s": 99.0},
        {"section_type": "content"},
    ]
    violations = st.validate_sections_against_template(tmpl, bad_sections)
    codes = {v.code for v in violations}
    assert {"section_count_mismatch", "section_type_mismatch", "duration_out_of_bounds", "missing_duration"} <= codes


def test_unknown_section_template_raises_value_error():
    with pytest.raises(ValueError, match="Unknown section template"):
        st.get_section_template("unknown_structure")


# ── G88: Whole-video style templates & look styles ──────────────────────────


def test_seven_video_style_templates_preserve_slugs_and_overrides():
    expected_slugs = {
        "dark-cinematic",
        "clean-educational",
        "tiktok-viral",
        "storytelling",
        "finance-business",
        "motivation",
        "podcast-style",
    }
    assert set(vsp.VIDEO_STYLE_TEMPLATES) == expected_slugs
    assert {row["slug"] for row in vsp.list_video_style_templates()} == expected_slugs

    orig = vsp.get_video_style_template("dark-cinematic")
    custom = vsp.get_video_style_template(
        "dark_cinematic",
        music_genre="ambient",
        caption_style={"font_size": 70},
    )
    assert custom.music_genre == "ambient"
    assert custom.caption_style["font_size"] == 70
    assert custom.caption_style["font_name"] == "Montserrat-ExtraBold"
    assert vsp.get_video_style_template("dark-cinematic") == orig


def test_apply_video_style_template_does_not_mutate_channel_config():
    cfg = ChannelConfig(niche="finance", audience="Retail investors")
    updated, treatment = vsp.apply_video_style_template(cfg, "finance-business", music_genre="ambient")
    assert cfg.template is None and cfg.caption_style is None
    assert updated.template == "minimal"
    assert updated.caption_style == "finance_serious"
    assert treatment["video_template_slug"] == "finance-business"
    assert treatment["music_genre"] == "ambient"
    assert treatment["color_accent"] == "#4ADE80"


def test_ten_whole_video_styles_prompts_grades_and_visual_aliases():
    expected_ids = {
        "oil_painting",
        "cinematic_realism",
        "anime_illustration",
        "watercolor",
        "dark_noir",
        "retro_vintage",
        "corporate_clean",
        "sci_fi_futuristic",
        "nature_documentary",
        "stock_footage",
    }
    assert set(vsp.WHOLE_VIDEO_STYLES) == expected_ids
    assert len(vsp.list_whole_video_styles()) == 10

    for sid in expected_ids:
        by_id = vsp.get_whole_video_style(sid)
        by_slug = vsp.get_whole_video_style(sid.replace("_", "-"))
        assert by_id == by_slug
        grade = vsp.get_style_ffmpeg_grade(by_id)
        assert grade.startswith("eq=contrast=") and "vignette=" in grade
        prompt = vsp.build_style_image_prompt("Federal Reserve", "Inside the central bank vault", by_id)
        if sid == "stock_footage":
            assert prompt == ""
        else:
            assert "Federal Reserve" in prompt and "central bank vault" in prompt
            resolved_vs = vs.resolve_visual_style(None, None, sid)
            assert resolved_vs is not None and resolved_vs.id == by_id.visual_style_slug

    with pytest.raises(ValueError, match="Unknown style"):
        vsp.get_whole_video_style("not_a_style")


# ── G89: Coin Financials treatment ──────────────────────────────────────────


def test_coin_financials_preset_prompts_grade_captions_and_keywords():
    preset = vsp.CoinFinancialsPreset()
    assert preset.images_per_section == 8
    assert preset.ken_burns_scale == 1.05
    assert preset.clip_duration_s == 5.0
    assert preset.watermark_text is None  # no hardcoded branding unless caller sets project watermark

    prompt = preset.build_image_prompt("The Federal Reserve printed trillions", "Monetary policy")
    assert "oil painting" in prompt and "Monetary policy" in prompt and "16:9" in prompt
    assert "eq=contrast=1.06" in preset.ffmpeg_grade_filter()

    spec = preset.to_caption_style_spec()
    assert spec.accent_color == "#FFD700"
    assert spec.words_per_page == 3
    page = cs.Page((Word("Federal", 0, 300), Word("Reserve", 300, 600), Word("policy", 600, 900)), 0, 1200)
    img = cs.draw_page(Image.new("RGBA", (1920, 1080)), page, spec, 400, 1920, 1080)
    assert img.getchannel("A").getbbox() is not None


def test_coin_financials_keyword_selection():
    assert vsp.select_highlight_keyword_index(["how", "the", "bank", "works"]) == 2
    assert vsp.select_highlight_keyword_index(["over", "500", "years"]) == 1
    assert vsp.select_highlight_keyword_index(["just", "plain", "words"]) == 2
    assert vsp.select_highlight_keyword_index(["my", "custom", "term"], extra_keywords=["custom"]) == 1
    with pytest.raises(ValueError, match="empty"):
        vsp.select_highlight_keyword_index([])
