import re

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
        assert row["animation"] in ("pop", "highlight", "sweep", "emoji", "boxed")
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
    assert 0.4 * 1920 < (box[1] + box[3]) / 2 < 0.85 * 1920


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
