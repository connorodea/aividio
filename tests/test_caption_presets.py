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


def test_unified_caption_catalog_validators_and_niche_auto():
    import argparse

    from video_studio import api, cli, custom_presets, presets

    cat_ids = {row["id"] for row in cs.catalog()}
    assert "pop" in cat_ids
    assert "outline-bold" in cat_ids
    assert "tiktok-viral" in cat_ids
    assert "finance-serious" in cat_ids

    # Direct JobCreate, PresetConfig, custom_presets, and CLI local choice all accept legacy presets
    for style in ("outline_bold", "tiktok_viral", "auto"):
        j = api.JobCreate(topic="Unified caption test", caption_style=style)
        assert j.caption_style == style
        pc = presets.PresetConfig(caption_style=style)
        assert pc.caption_style == style
        ccp = custom_presets._coerce_caption_preset({"style": style})
        assert ccp is not None and ccp.style == style
        choice = cli._local_caption_choice(
            argparse.Namespace(caption_style=style, caption_emoji=None, caption_font_file=None)
        )
        assert choice is not None and choice.style == style

    # CaptionOptions carries niche so 'auto' resolves to finance-serious instead of outline-bold
    opts = CaptionOptions(style="auto", niche="finance")
    assert cs.get_style(opts.style, niche=opts.niche).id == "finance-serious"


def test_preset_font_timing_and_multi_highlight_colors_render_distinctly():
    spec = cs.get_style("tiktok_viral")
    assert spec.font_name == "Montserrat-Black"
    assert spec.word_gap_ms == 40
    assert spec.highlight_colors == ("#FF0050", "#00F2EA", "#FFFC00")

    # Preview / draw_page uses bundled Montserrat, NOT DejaVu
    page = cs.Page((Word("Make", 0, 300), Word("money", 300, 600)), 0, 1000)
    with_preset_font = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 400, 540, 960)
    with_dejavu = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 400, 540, 960, font_path=cs.FONT_PATH)
    assert with_preset_font.tobytes() != with_dejavu.tobytes()

    # Multi-color highlight cycles across word boundaries (#FF0050 on word 0, #00F2EA on word 1)
    f0 = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 100, 540, 960)
    f1 = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 420, 540, 960)
    pink_0 = sum(1 for r, g, b, a in f0.getdata() if a > 180 and r > 220 and g < 40 and b > 50)
    cyan_1 = sum(1 for r, g, b, a in f1.getdata() if a > 180 and r < 40 and g > 210 and b > 200)
    assert pink_0 > 200, f"expected pink #FF0050 highlight on word 0, got {pink_0}"
    assert cyan_1 > 200, f"expected cyan #00F2EA highlight on word 1, got {cyan_1}"

    # Changing word_gap_ms from 40 to 500 changes the spec AND delays word 1's highlight boundary
    slow_spec = cp.create_custom_caption_style("tiktok-slow", base="tiktok_viral", word_gap_ms=500)
    assert slow_spec.word_gap_ms == 500
    assert slow_spec != spec
    f1_slow_early = cs.draw_page(Image.new("RGBA", (540, 960)), page, slow_spec, 420, 540, 960)
    f1_slow_late = cs.draw_page(Image.new("RGBA", (540, 960)), page, slow_spec, 860, 540, 960)
    assert f1_slow_early.tobytes() != f1_slow_late.tobytes()


def test_custom_caption_overrides_validate_ranges_and_margin_only():
    from pydantic import ValidationError

    with pytest.raises((ValueError, ValidationError)):
        cp.create_custom_caption_style("zero-words", base="pop", words_per_line=0)
    with pytest.raises((ValueError, ValidationError)):
        cp.create_custom_caption_style("too-many-words", base="pop", words_per_page=9)

    low_margin = cp.create_custom_caption_style("margin-low", base="pop", margin_bottom=40)
    high_margin = cp.create_custom_caption_style("margin-high", base="pop", margin_bottom=110)
    assert high_margin.caption_style.y_ratio < low_margin.caption_style.y_ratio


def test_montserrat_manifest_checksums_and_unsupported_script_fallback():
    import hashlib
    import json

    from video_studio import text_shaping

    manifest = json.loads(text_shaping.FONT_MANIFEST_PATH.read_text(encoding="utf-8"))
    by_id = {entry["id"]: entry for entry in manifest["fonts"]}
    for font_id, path in (
        ("montserrat-bold", cp.MONTSERRAT_BOLD_PATH),
        ("montserrat-semibold", cp.MONTSERRAT_SEMIBOLD_PATH),
    ):
        assert font_id in by_id, f"{font_id} missing from assets/fonts/manifest.json"
        entry = by_id[font_id]
        assert entry["storage"] == "bundled"
        assert entry["license"] == "OFL-1.1"
        assert entry["license_file"] == "OFL-Montserrat.txt"
        assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert entry["size_bytes"] == path.stat().st_size

    # ASCII + Euro stays on Montserrat; Arabic and Chinese fall back away from Montserrat
    assert text_shaping.select_font_path("Save €100 now", preferred=cp.MONTSERRAT_BOLD_PATH) == cp.MONTSERRAT_BOLD_PATH
    assert (
        text_shaping.select_font_path("مرحبا بالعالم", preferred=cp.MONTSERRAT_BOLD_PATH)
        == text_shaping.ARABIC_FONT_PATH
    )
    assert text_shaping.select_font_path("你好世界", preferred=cp.MONTSERRAT_BOLD_PATH) != cp.MONTSERRAT_BOLD_PATH


@pytest.mark.db
def test_caption_styles_http_direct_job_and_finance_channel_auto(client, make_tenant, monkeypatch):
    import uuid

    queued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: queued.append(job_id))
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)

    _, headers = make_tenant("caption-unify")

    # Catalog includes legacy styles and preview works for them
    cat = client.get("/v1/caption-styles", headers=headers)
    assert cat.status_code == 200
    ids = {row["id"] for row in cat.json()}
    assert {"pop", "outline-bold", "tiktok-viral", "finance-serious"} <= ids
    prev = client.get("/v1/caption-styles/tiktok-viral/preview.png")
    assert prev.status_code == 200 and prev.content[:4] == b"\x89PNG"

    # Direct JobCreate accepts outline_bold and tiktok_viral
    for style in ("outline_bold", "tiktok_viral"):
        r = client.post("/v1/jobs", headers=headers, json={"topic": f"Direct {style}", "caption_style": style})
        assert r.status_code == 202, r.text
        assert r.json()["options"]["caption_style"] == style

    # Finance channel with caption_style='auto' resolves using niche='finance' -> finance-serious
    ch = client.post(
        "/v1/channels",
        headers=headers,
        json={"slug": "fin-auto", "name": "Finance Auto", "config": {"niche": "finance", "caption_style": "auto"}},
    )
    assert ch.status_code == 201, ch.text
    r_ch = client.post("/v1/jobs", headers=headers, json={"topic": "Fed rates", "channel_id": ch.json()["id"]})
    assert r_ch.status_code == 202, r_ch.text
    assert r_ch.json()["options"]["caption_style"] == "finance-serious"


def test_fast_caption_word_gap_never_drops_last_word(tmp_path):
    """Finding 11: a fast 450 ms wave-text cue with 3x150 ms words must render the last word before page end."""
    import hashlib

    from video_studio.timeline import CaptionWord

    spec = cs.get_style("wave-text")
    assert spec.word_gap_ms == 80
    words_3 = (
        CaptionWord(text="one", start_ms=0, end_ms=150),
        CaptionWord(text="two", start_ms=150, end_ms=300),
        CaptionWord(text="go", start_ms=300, end_ms=450),
    )
    page_3 = cs.Page(words=words_3, start_ms=0, end_ms=450)
    starts = cs._word_starts(page_3, spec)
    assert all(s < page_3.end_ms for s in starts), f"word delayed past page end: {starts}"

    page_2 = cs.Page(words=words_3[:2], start_ms=0, end_ms=450)
    cs.rasterize([page_3], spec, total_ms=450, out_dir=tmp_path / "p3", width=360, height=640)
    cs.rasterize([page_2], spec, total_ms=450, out_dir=tmp_path / "p2", width=360, height=640)

    def _frame_hashes(out_dir):
        concat = (out_dir / "captions.txt").read_text(encoding="utf-8")
        names = [line.split("'")[1] for line in concat.splitlines() if line.startswith("file '")]
        return [hashlib.sha256((out_dir / n).read_bytes()).hexdigest() for n in names]

    assert _frame_hashes(tmp_path / "p3") != _frame_hashes(tmp_path / "p2"), "removing last word did not change frames"


def test_custom_accent_color_replaces_legacy_palette_pixels():
    """Finding 19: overriding accent_color on a multi-color legacy preset (tiktok) draws the requested color."""
    from PIL import Image

    from video_studio.timeline import CaptionWord

    custom = cp.create_custom_caption_style("custom-blue", base="tiktok", accent_color="#13579B")
    assert custom.accent_color == "#13579B"
    assert custom.highlight_colors == ("#13579B",)

    page = cs.Page(
        words=(
            CaptionWord(text="first", start_ms=0, end_ms=500),
            CaptionWord(text="second", start_ms=500, end_ms=1000),
        ),
        start_ms=0,
        end_ms=1000,
    )
    img = cs.draw_page(Image.new("RGBA", (640, 360), (0, 0, 0, 0)), page, custom, t_ms=150, width=640, height=360)
    pixels = list(img.getdata())
    custom_blue = sum(
        1 for r, g, b, a in pixels if a > 180 and abs(r - 0x13) < 20 and abs(g - 0x57) < 20 and abs(b - 0x9B) < 20
    )
    tiktok_pink = sum(1 for r, g, b, a in pixels if a > 180 and r > 220 and g < 40 and b > 50)
    assert custom_blue > 50, f"expected custom #13579B pixels, got {custom_blue}"
    assert tiktok_pink == 0, f"legacy #FF0050 leaked through: {tiktok_pink}"

    # Explicitly supplying both highlight_colors and accent_color keeps the explicit palette
    multi = cp.create_custom_caption_style(
        "custom-multi", base="tiktok", highlight_colors=["#112233", "#445566"], accent_color="#112233"
    )
    assert multi.highlight_colors == ("#112233", "#445566")


def test_coin_financials_caption_style_and_priority_keyword():
    """Keep pure coin-financials caption style & priority keyword selection tested."""
    from PIL import Image

    from video_studio.timeline import CaptionWord

    spec = cs.get_style("coin-financials")
    assert spec.id == "coin-financials"
    assert spec.keyword_highlight_mode == "priority_keyword"
    assert cp.select_highlight_keyword_index(["how", "the", "bank", "works"]) == 2
    assert cp.select_highlight_keyword_index(["over", "500", "years"]) == 1
    assert cp.select_highlight_keyword_index(["just", "plain", "words"]) == 2
    assert cp.select_highlight_keyword_index(["my", "custom", "term"], extra_keywords=["custom"]) == 1
    with pytest.raises(ValueError):
        cp.select_highlight_keyword_index([])

    page = cs.Page(
        words=(
            CaptionWord(text="the", start_ms=0, end_ms=400),
            CaptionWord(text="bank", start_ms=400, end_ms=800),
            CaptionWord(text="works", start_ms=800, end_ms=1200),
        ),
        start_ms=0,
        end_ms=1200,
    )
    img_early = cs.draw_page(Image.new("RGBA", (640, 360), (0, 0, 0, 0)), page, spec, t_ms=100, width=640, height=360)
    img_late = cs.draw_page(Image.new("RGBA", (640, 360), (0, 0, 0, 0)), page, spec, t_ms=1000, width=640, height=360)
    assert img_early.tobytes() == img_late.tobytes()
