"""Tests for the video template catalog (video_studio.templates, VS-04-002).

Exercises only the public API: TEMPLATES, Template, DEFAULT_TEMPLATE,
get_template(), and catalog().
"""

import json
import re

import pytest
from pydantic import ValidationError

from video_studio.templates import (
    DEFAULT_TEMPLATE,
    TEMPLATES,
    Template,
    catalog,
    get_template,
)
from video_studio.timeline import CaptionStyle

EXPECTED_IDS = ("bold", "minimal", "karaoke", "calm", "vintage-film", "vhs", "cinematic")
ALLOWED_MOTIONS = frozenset({"zoom_in", "zoom_out", "none"})
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")  # lowercase words joined by single hyphens


def test_registry_contains_exactly_the_specified_ids():
    assert isinstance(TEMPLATES, dict)
    assert set(TEMPLATES) == set(EXPECTED_IDS)
    for template_id, template in TEMPLATES.items():
        assert isinstance(template, Template)
        assert template.id == template_id
        assert SLUG_RE.fullmatch(template.id)


def test_default_template_is_bold():
    assert DEFAULT_TEMPLATE == "bold"
    assert DEFAULT_TEMPLATE in TEMPLATES
    assert get_template(DEFAULT_TEMPLATE) == TEMPLATES["bold"]


def test_get_template_returns_each_registered_template():
    for template_id, template in TEMPLATES.items():
        assert get_template(template_id) == template


def test_get_template_unknown_id_raises_keyerror_listing_valid_ids():
    with pytest.raises(KeyError) as excinfo:
        get_template("does-not-exist")
    message = str(excinfo.value)
    for template_id in EXPECTED_IDS:
        assert template_id in message


def test_every_template_revalidates_from_its_dump():
    for template in TEMPLATES.values():
        assert Template.model_validate(template.model_dump()) == template


def test_every_template_field_respects_the_specified_ranges():
    for template in TEMPLATES.values():
        assert template.canvas == (1080, 1920)
        assert 2 <= template.words_per_caption <= 6
        assert 130 <= template.tts_words_per_minute <= 200
        assert 300 <= template.tail_ms <= 1500
        assert 1 <= len(template.motion_pattern) <= 4
        assert set(template.motion_pattern) <= ALLOWED_MOTIONS
        assert isinstance(template.caption_style, CaptionStyle)
        style = template.caption_style
        assert 16 <= style.font_size <= 200
        assert 0 <= style.stroke_width <= 20
        assert 0.2 < style.max_width_ratio <= 1.0
        assert 0.0 <= style.y_ratio <= 1.0


def test_templates_are_pairwise_distinct_and_sensible():
    templates = list(TEMPLATES.values())
    assert len({t.name for t in templates}) == len(templates)
    assert len({t.description for t in templates}) == len(templates)
    styles = {json.dumps(t.caption_style.model_dump(), sort_keys=True) for t in templates}
    assert len(styles) == len(templates)
    for template in templates:
        assert template.name.strip()
        assert template.description.strip()


def test_bold_uses_the_default_caption_style():
    bold = TEMPLATES["bold"]
    style = bold.caption_style
    assert style == CaptionStyle()
    assert style.text_color == "#FFFFFF"
    assert style.stroke_color == "#000000"
    assert style.box_color == "#000000A0"
    assert style.y_ratio == 0.72
    assert bold.words_per_caption == 4
    assert bold.tts_words_per_minute == 165


def test_minimal_is_small_unboxed_with_thin_stroke():
    template = TEMPLATES["minimal"]
    style = template.caption_style
    assert style.font_size < 68  # smaller than the 68 default
    assert style.box_color is None
    assert 0 < style.stroke_width < 6  # thin relative to the 6 default
    assert style.y_ratio == 0.82
    assert template.words_per_caption == 5
    assert template.tts_words_per_minute == 160
    pattern = template.motion_pattern
    assert "none" in pattern
    # "mostly none": at least half of the cycled motions are static.
    assert pattern.count("none") >= len(pattern) - pattern.count("none")


def test_karaoke_is_large_yellow_heavy_stroke_and_centred():
    template = TEMPLATES["karaoke"]
    style = template.caption_style
    assert style.font_size > 68
    assert style.text_color == "#FFE600"
    assert style.stroke_color == "#000000"
    assert style.stroke_width > 6  # thick relative to the 6 default
    assert style.box_color is None
    assert style.y_ratio == 0.5
    assert template.words_per_caption == 2
    assert template.tts_words_per_minute == 170


def test_calm_is_soft_offwhite_translucent_with_alternating_zoom():
    template = TEMPLATES["calm"]
    style = template.caption_style
    assert style.text_color == "#F5F5F0"
    assert style.box_color == "#00000066"
    assert style.y_ratio == 0.78
    assert template.words_per_caption == 5
    assert template.tts_words_per_minute == 145
    pattern = template.motion_pattern
    assert "none" not in pattern
    assert {"zoom_in", "zoom_out"} <= set(pattern)
    # alternating: no two consecutive scenes share the same motion
    assert all(a != b for a, b in zip(pattern, pattern[1:], strict=False))


def _bold_kwargs():
    return TEMPLATES["bold"].model_dump()


@pytest.mark.parametrize(
    "overrides",
    [
        {"words_per_caption": 1},
        {"words_per_caption": 7},
        {"tts_words_per_minute": 129},
        {"tts_words_per_minute": 201},
        {"tail_ms": 299},
        {"tail_ms": 1501},
        {"motion_pattern": []},
        {"motion_pattern": ["zoom_in"] * 5},
        {"motion_pattern": ["tilt_up"]},
        {"canvas": (1919, 1080)},
        {"canvas": (1920, 1079)},
        {"canvas": (0, 1080)},
    ],
)
def test_template_rejects_out_of_spec_values(overrides):
    with pytest.raises(ValidationError):
        Template(**{**_bold_kwargs(), **overrides})


@pytest.mark.parametrize("motion", ["push_in", "pull_out", "pan_left", "pan_right", "parallax"])
def test_template_accepts_landscape_canvas_and_new_motions(motion):
    template = Template(**{**_bold_kwargs(), "canvas": (1920, 1080), "motion_pattern": [motion]})
    assert template.canvas == (1920, 1080)
    assert template.motion_for(0) == motion


def test_templates_are_frozen():
    assert Template.model_config.get("frozen") is True
    for template in TEMPLATES.values():
        with pytest.raises((ValidationError, TypeError)):  # pydantic v2 raises a frozen ValidationError
            template.name = "mutation must fail"
        assert template.name != "mutation must fail"


def test_catalog_is_ordered_with_bold_first_and_complete():
    entries = catalog()
    assert isinstance(entries, list)
    assert entries
    assert entries[0]["id"] == DEFAULT_TEMPLATE == "bold"
    ids = [entry["id"] for entry in entries]
    assert set(ids) == set(TEMPLATES)
    assert len(ids) == len(set(ids))


def test_catalog_entries_mirror_their_templates():
    for entry in catalog():
        template = TEMPLATES[entry["id"]]
        assert {"id", "name", "description", "caption_style"} <= set(entry)
        assert entry["name"] == template.name
        assert entry["description"] == template.description
        assert isinstance(entry["caption_style"], dict)
        assert entry["caption_style"] == template.caption_style.model_dump()


def test_catalog_round_trips_through_json():
    entries = catalog()
    # fails if any value is not a JSON-native type
    assert json.loads(json.dumps(entries)) == entries
