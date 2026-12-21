import re
import typing

import pytest
from PIL import Image

from video_studio import caption_styles as cs
from video_studio.edit_ops import Word
from video_studio.templates import catalog as template_catalog


def words(text: str, step: int = 300) -> list[Word]:
    return [Word(t, i * step, i * step + step - 20) for i, t in enumerate(text.split())]


def test_at_least_four_animated_styles_with_distinct_animations():
    assert len(cs.STYLES) >= 4
    assert len({s.animation for s in cs.STYLES.values()}) >= 4
    assert cs.DEFAULT_STYLE in cs.STYLES


def test_catalog_has_the_template_schema_plus_animation():
    template_keys = set(template_catalog()[0]) - {"voice"}  # a caption style has no narration voice
    for row in cs.catalog():
        assert template_keys <= set(row)
        assert set(row["caption_style"]) == set(template_catalog()[0]["caption_style"])
        assert row["animation"] in typing.get_args(cs.Animation)
        assert row["position"] in ("upper", "middle", "lower") and isinstance(row["box"], bool)
        if row["id"] in cs.STYLES:
            assert row["font"] == cs.FONT_NAME
        else:
            assert isinstance(row["font"], str) and bool(row["font"])
        assert isinstance(row["emoji"], bool)
        assert re.fullmatch(r"#[0-9A-F]{6}", row["accent_color"])


def test_get_style_unknown_lists_valid_ids():
    with pytest.raises(KeyError, match="pop"):
        cs.get_style("nope")


def test_group_pages_respects_size_sentence_ends_and_pauses():
    ws = words("one two three four. five six") + [Word("later", 5000, 5300)]
    pages = cs.group_pages(ws, max_words=3)
    assert [p.text for p in pages] == ["one two three", "four.", "five six", "later"]
    # a page holds until the next one starts, or 500 ms after its last word
    assert pages[0].end_ms == pages[1].start_ms
    assert pages[2].end_ms == ws[5].end_ms + 500
    assert pages[-1].end_ms == 5800


def test_group_pages_breaks_long_text_by_characters():
    pages = cs.group_pages(words("internationalization responsibilities"), max_words=4, max_chars=20)
    assert len(pages) == 2


def test_emoji_keyword_map_and_keywords():
    assert cs.icon_for("Money!") == "money" and cs.icon_for("FAST") == "bolt" and cs.icon_for("table") is None
    assert cs.is_keyword("100") and cs.is_keyword("never") and not cs.is_keyword("table")


@pytest.mark.parametrize("kind", sorted(set(cs.EMOJI_KEYWORDS.values())))
def test_every_icon_draws_something(kind):
    icon = cs.draw_icon(kind, 64)
    assert icon.size == (64, 64) and icon.getbbox() is not None


def test_unknown_icon_is_an_error():
    with pytest.raises(ValueError):
        cs.draw_icon("nope", 32)


def _alpha_box(img: Image.Image):
    return img.getchannel("A").getbbox()


def test_pop_shows_only_spoken_words_centred():
    page = cs.Page(tuple(words("take action now")), 0, 900)
    spec = cs.get_style("pop")
    early = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 150, 540, 960)
    late = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 800, 540, 960)
    e, lt = _alpha_box(early), _alpha_box(late)
    assert e is not None and lt is not None
    assert e[2] - e[0] < lt[2] - lt[0]  # more words drawn later
    assert abs((e[0] + e[2]) / 2 - 270) < 20  # the first word alone is centred


@pytest.mark.parametrize("style_id", list(cs.STYLES))
def test_every_style_draws_inside_the_frame(style_id):
    spec = cs.get_style(style_id)
    page = cs.Page(tuple(words("make more money fast")), 0, 1200)
    img = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 700, 1080, 1920)
    box = _alpha_box(img)
    assert box is not None and box[0] >= 0 and box[2] <= 1080
    # Everything, icons included, stays clear of the platform's header and bottom controls.
    assert box[1] >= cs.SAFE_TOP * 1920 and box[3] <= cs.SAFE_BOTTOM * 1920


def test_layout_shrinks_long_words_to_fit_two_lines():
    spec = cs.get_style("pop")
    placed, size = cs._layout(["SUPERCALIFRAGILISTICEXPIALIDOCIOUS"], spec, 1080, 1920)
    assert size < spec.caption_style.font_size
    assert placed[0].width <= 1080 * spec.caption_style.max_width_ratio or size <= 28


def test_hook_draws_at_top_and_fades():
    spec = cs.get_style("pop")
    hook = cs.Hook("Three things nobody tells you", 2000)
    shown = Image.new("RGBA", (540, 960))
    cs.draw_hook(shown, hook, spec, 500, 540, 960)
    box = _alpha_box(shown)
    assert box is not None and box[3] < 960 * 0.35
    gone = Image.new("RGBA", (540, 960))
    cs.draw_hook(gone, hook, spec, 2100, 540, 960)
    assert _alpha_box(gone) is None
    fading = Image.new("RGBA", (540, 960))
    cs.draw_hook(fading, hook, spec, 1900, 540, 960)
    assert max(fading.getchannel("A").getdata()) < max(shown.getchannel("A").getdata())


def _concat_entries(path):
    text = path.read_text().splitlines()
    assert text[0] == "ffconcat version 1.0"
    files = [line.split("'")[1] for line in text if line.startswith("file ")]
    durations = [float(line.split()[1]) for line in text if line.startswith("duration ")]
    return files, durations


def test_rasterize_covers_the_whole_video_and_dedupes(tmp_path):
    pages = cs.group_pages(words("hello there friends this is fast"), 3)
    raster = cs.rasterize(pages, cs.get_style("highlight"), 3000, tmp_path, 270, 480, cs.Hook("Hi", 1000))
    files, durations = _concat_entries(raster.concat_file)
    assert sum(durations) == pytest.approx(3.0, abs=0.01)
    assert files[-1] == files[-2]  # last entry repeated for the concat demuxer
    assert raster.images == len(list(tmp_path.glob("cap_*.png")))
    assert raster.images < raster.frames + 1
    assert all(d > 0 for d in durations)


def test_rasterize_sweep_has_intermediate_frames(tmp_path):
    pages = [cs.Page((Word("loooong", 0, 1000),), 0, 1000)]
    raster = cs.rasterize(pages, cs.get_style("sweep"), 1000, tmp_path, 270, 480)
    assert raster.images >= 8


def test_rasterize_with_nothing_to_draw(tmp_path):
    raster = cs.rasterize([], cs.get_style("pop"), 1500, tmp_path, 64, 64)
    files, durations = _concat_entries(raster.concat_file)
    assert sum(durations) == pytest.approx(1.5) and raster.images == 1


def test_render_preview_writes_png(tmp_path):
    for spec in cs.STYLES.values():
        out = cs.render_preview(spec, tmp_path / f"{spec.id}.png", 270, 480)
        assert Image.open(out).size == (270, 480) and _alpha_box(Image.open(out)) is not None


def test_every_style_has_a_dashboard_preview_still():
    from pathlib import Path

    previews = Path(__file__).resolve().parents[1] / "web" / "public" / "caption-styles"
    style_ids = [row["id"] for row in cs.catalog()]
    missing = [style_id for style_id in style_ids if not (previews / f"{style_id}.png").is_file()]
    assert missing == []
    for style_id in style_ids:
        img = Image.open(previews / f"{style_id}.png")
        assert img.size == (540, 960) and _alpha_box(img) is not None


# ---------- style pack (VS-07-005) ----------


def test_pack_has_twelve_named_styles_and_covers_every_look():
    assert len(cs.STYLES) >= 12
    rows = cs.catalog()
    assert len({r["name"] for r in rows}) == len(rows)
    assert {r["position"] for r in rows} == {"upper", "middle", "lower"}
    assert any(r["box"] for r in rows) and any(not r["box"] for r in rows)
    assert any(r["emoji"] for r in rows) and any(r["active_word"] for r in rows)
    assert {"static", "fade", "underline", "bounce", "highlight"} <= {r["animation"] for r in rows}
    # Existing ids keep their look: uploads that chose them render the same.
    assert cs.get_style("pop").animation == "pop" and not cs.get_style("pop").emoji
    assert cs.get_style("emoji").shows_emoji


def test_highlight_colours_only_the_active_word():
    spec = cs.get_style("neon")
    page = cs.Page(tuple(words("one two three")), 0, 900)
    img = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 350, 1080, 1920)  # "two" is being spoken
    placed, _ = cs._layout(["ONE", "TWO", "THREE"], spec, 1080, 1920)
    cyan = (0, 245, 255)

    def accent_pixels(p):
        box = (round(p.cx - p.width / 2), round(p.cy - 30), round(p.cx + p.width / 2), round(p.cy + 30))
        region = img.crop(box).convert("RGB")
        return sum(1 for px in region.getdata() if sum(abs(a - b) for a, b in zip(px, cyan, strict=True)) < 60)

    assert accent_pixels(placed[1]) > 200
    assert accent_pixels(placed[0]) == 0 and accent_pixels(placed[2]) == 0


def test_underline_bar_follows_the_spoken_word():
    spec = cs.get_style("underline")
    page = cs.Page(tuple(words("left middle right")), 0, 900)
    placed, size = cs._layout(["LEFT", "MIDDLE", "RIGHT"], spec, 1080, 1920)

    def bar_centre(t, word):
        bar_y = round(placed[word].cy + size * 0.55)
        img = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, t, 1080, 1920)
        row = img.crop((0, bar_y, 1080, bar_y + 1)).convert("RGB")
        xs = [x for x, px in enumerate(row.getdata()) if px[0] > 200 and px[1] < 120]
        return sum(xs) / len(xs)

    assert abs(bar_centre(200, 0) - placed[0].cx) < 20
    assert abs(bar_centre(800, 2) - placed[2].cx) < 20


def test_fade_reveals_words_gradually():
    spec = cs.get_style("soft-fade")
    page = cs.Page(tuple(words("slowly fading in")), 0, 900)
    first = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 0, 540, 960)
    later = cs.draw_page(Image.new("RGBA", (540, 960)), page, spec, 250, 540, 960)
    assert max(first.getchannel("A").getdata()) < max(later.getchannel("A").getdata())
    later_words = cs.Page((Word("x", 100, 380), Word("y", 400, 680)), 100, 900)
    before = cs.draw_page(Image.new("RGBA", (540, 960)), later_words, spec, 50, 540, 960)
    assert before.getchannel("A").getbbox() is None  # nothing before the first word is spoken


def test_box_styles_draw_a_box_behind_the_text():
    spec = cs.get_style("classic")
    page = cs.Page(tuple(words("boxed subtitle text")), 0, 900)
    img = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 500, 1080, 1920)
    box = _alpha_box(img)
    placed, _ = cs._layout([cs._display(w.text, spec) for w in page.words], spec, 1080, 1920)
    # the dark box reaches past the text on both sides and is opaque-ish between words
    assert box[0] < min(p.cx - p.width / 2 for p in placed) - 10
    gap_x = round((placed[0].cx + placed[0].width / 2 + placed[1].cx - placed[1].width / 2) / 2)
    assert img.getpixel((gap_x, round(placed[0].cy)))[3] > 150


def test_emoji_can_be_turned_on_for_any_style():
    spec = cs.get_style("highlight").model_copy(update={"emoji": True})
    page = cs.Page(tuple(words("make more money")), 0, 900)
    plain = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, cs.get_style("highlight"), 800, 1080, 1920)
    icons = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 800, 1080, 1920)
    assert _alpha_box(icons)[1] < _alpha_box(plain)[1] - 50  # the icon sits above the caption


def test_upper_styles_stay_below_the_safe_top():
    for spec in cs.STYLES.values():
        long = cs.Page(tuple(words("a much longer caption that wraps onto two lines here")), 0, 4000)
        img = cs.draw_page(Image.new("RGBA", (1080, 1920)), long, spec, 3900, 1080, 1920)
        box = _alpha_box(img)
        assert box[1] >= cs.SAFE_TOP * 1920 and box[3] <= cs.SAFE_BOTTOM * 1920, spec.id


def test_custom_font_changes_the_drawing_and_bad_font_falls_back(tmp_path):
    from tests.caption_font_fixtures import small_font

    font = small_font(tmp_path)
    spec = cs.get_style("classic")
    page = cs.Page(tuple(words("Font check")), 0, 900)
    default = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 500, 1080, 1920)
    custom = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 500, 1080, 1920, font_path=font)
    assert default.tobytes() != custom.tobytes()
    broken = tmp_path / "broken.ttf"
    broken.write_bytes(b"not a font")
    fallback = cs.draw_page(Image.new("RGBA", (1080, 1920)), page, spec, 500, 1080, 1920, font_path=broken)
    assert fallback.tobytes() == default.tobytes()


def test_preview_on_background_is_opaque(tmp_path):
    out = cs.render_preview(cs.get_style("headline"), tmp_path / "p.png", 360, 640, background=True)
    img = Image.open(out)
    assert img.size == (360, 640) and img.getchannel("A").getextrema() == (255, 255)


# ---------- 20+ style pack (S1) ----------


def test_pack_has_twenty_plus_styles_with_creator_looks():
    assert len(cs.STYLES) >= 22
    assert {"hormozi", "beast", "documentary", "podcast", "retro", "comic", "mint", "breaking"} <= set(cs.STYLES)
    rows = cs.catalog()
    assert len({r["name"] for r in rows}) == len(rows)
    # Each new look differs from every other in at least one of colour, position, animation or size.
    looks = {
        (s.animation, s.accent_color, s.caption_style.text_color, s.caption_style.y_ratio, s.caption_style.font_size)
        for s in cs.STYLES.values()
    }
    assert len(looks) == len(cs.STYLES)


@pytest.mark.parametrize("template", cs.HOOK_TEMPLATES)
def test_every_hook_template_draws_in_the_top_third_and_vanishes(template):
    spec = cs.get_style("pop")
    hook = cs.Hook("Three things nobody tells you", 2000, template)
    shown = Image.new("RGBA", (540, 960))
    cs.draw_hook(shown, hook, spec, 900, 540, 960)
    box = _alpha_box(shown)
    assert box is not None and box[3] < 960 * 0.4
    gone = Image.new("RGBA", (540, 960))
    cs.draw_hook(gone, hook, spec, 2100, 540, 960)
    assert _alpha_box(gone) is None


def test_hook_templates_look_different():
    spec = cs.get_style("pop")
    frames = []
    for template in cs.HOOK_TEMPLATES:
        img = Image.new("RGBA", (540, 960))
        cs.draw_hook(img, cs.Hook("Three things nobody tells you", 2000, template), spec, 900, 540, 960)
        frames.append(img.tobytes())
    assert len(set(frames)) == len(frames)


def test_banner_hook_spans_the_full_width():
    img = Image.new("RGBA", (540, 960))
    cs.draw_hook(img, cs.Hook("Stop scrolling", 2000, "banner"), cs.get_style("pop"), 900, 540, 960)
    box = _alpha_box(img)
    assert box[0] == 0 and box[2] == 540


def test_slide_hook_enters_from_the_left():
    spec = cs.get_style("pop")
    early, late = Image.new("RGBA", (540, 960)), Image.new("RGBA", (540, 960))
    cs.draw_hook(early, cs.Hook("Stop scrolling", 2000, "slide"), spec, 50, 540, 960)
    cs.draw_hook(late, cs.Hook("Stop scrolling", 2000, "slide"), spec, 900, 540, 960)
    assert _alpha_box(early)[2] < _alpha_box(late)[2]


def test_unknown_hook_template_is_rejected():
    with pytest.raises(ValueError, match="hook template"):
        cs.Hook("x", 2000, "sparkle")


def test_caption_options_validate_hook_template():
    from video_studio.caption_pipeline import CaptionOptions

    assert CaptionOptions(hook_template="banner").hook_template == "banner"
    assert CaptionOptions().hook_template == "card"
    with pytest.raises(ValueError, match="hook template"):
        CaptionOptions(hook_template="sparkle")
