"""The style catalog (UPS-696): models, video types, reference clips and make-like prompts. No database needed."""

import json
import re

import pytest

from video_studio import catalog
from video_studio.config import Settings
from video_studio.templates import TEMPLATES

# Words a first-time user should never meet in text the catalog produces.
JARGON = re.compile(r"\b(render\w*|job|tenant|pipeline|api key|preset|endpoint|wired)\b", re.IGNORECASE)


def _ref(ref_id, model, type_id, **extra):
    base = {
        "id": ref_id,
        "model": model,
        "type": type_id,
        "prompt": "a bee on a flower",
        "cost_usd": 0.05,
        "created_at": "2026-11-01T12:00:00Z",
        "url": "https://example.com/clip.mp4",
    }
    base.update(extra)
    return catalog.Reference.model_validate(base)


# ---------------------------------------------------------------- models


def test_wired_video_models_are_exactly_the_ones_the_providers_call():
    # Replicate and fal are the only AI-video providers; their model ids are the settings defaults.
    fields = Settings.model_fields
    wired_video = {m.id for m in catalog.MODELS if m.kind == "ai-video" and m.wired}
    assert wired_video == {fields["replicate_video_model"].default, fields["fal_video_model"].default}


def test_unwired_models_are_marked_not_wired():
    unwired = {m.id: m for m in catalog.MODELS if not m.wired}
    assert "animationunlimited" in unwired  # private generator, not bundled: cannot run here
    listed = {row["id"]: row for row in catalog.list_models()}
    assert listed["animationunlimited"]["wired"] is False
    assert listed["wan-video/wan-2.2-i2v-fast"]["wired"] is True


def test_model_entries_are_plain_and_complete():
    for model in catalog.list_models():
        assert set(model) == {"id", "name", "vendor", "kind", "wired", "strengths"}
        assert model["kind"] in ("ai-video", "engine")
        assert model["strengths"] and not JARGON.search(model["strengths"]), model["id"]


# ---------------------------------------------------------------- video types


def test_types_come_only_from_real_templates():
    assert catalog.TYPES, "the catalog needs at least one video type"
    for video_type in catalog.TYPES:
        assert video_type.templates, video_type.id
        assert set(video_type.templates) <= set(TEMPLATES), video_type.id


def test_a_type_built_on_a_missing_template_is_dropped_not_invented():
    specs = (
        ("ghost", "Ghost style", "Made from a template that does not exist.", ("no-such-template",)),
        ("plain", "Plain style", "Made from a real template.", ("bold",)),
    )
    kept = catalog.derive_types(specs, TEMPLATES)
    assert [t.id for t in kept] == ["plain"]


def test_type_names_and_descriptions_use_plain_words():
    for video_type in catalog.list_types():
        assert not JARGON.search(video_type["name"] + " " + video_type["description"]), video_type["id"]
        assert video_type["templates"], video_type["id"]
        assert video_type["default_template"] == video_type["templates"][0]


def test_type_templates_list_names_not_only_ids():
    shorts = catalog.type_detail("shorts", ())
    assert shorts["default_template"] == "karaoke"
    assert {"id": "karaoke", "name": "Karaoke"} in shorts["templates"]


def test_unknown_type_is_a_key_error_with_a_plain_message():
    with pytest.raises(KeyError, match="No style called 'nope'"):
        catalog.type_detail("nope", ())


# ---------------------------------------------------------------- reference clips


def test_references_are_empty_by_default_and_never_faked():
    assert catalog.load_references() == ()
    assert json.loads(catalog.REFERENCES_PATH.read_text()) == {"references": []}


def test_reference_needs_a_known_model_type_and_a_file_or_url(tmp_path):
    path = tmp_path / "refs.json"
    good = {
        "id": "r1",
        "model": "fal-ai/ltx-video",
        "type": "shorts",
        "prompt": "a bee",
        "cost_usd": 0.1,
        "created_at": "2026-11-01T12:00:00Z",
        "file": "clips/bee.mp4",
    }
    path.write_text(json.dumps({"references": [good]}))
    assert [r.id for r in catalog.load_references(path)] == ["r1"]

    for bad in (
        {**good, "model": "not-a-model"},
        {**good, "type": "not-a-type"},
        {**good, "file": None},
    ):
        path.write_text(json.dumps({"references": [bad]}))
        with pytest.raises(ValueError):
            catalog.load_references(path)


def test_more_like_this_is_clips_sharing_a_model_with_this_types_clips():
    wan, ltx = "wan-video/wan-2.2-i2v-fast", "fal-ai/ltx-video"
    refs = (
        _ref("a", wan, "shorts"),
        _ref("b", wan, "explainer"),
        _ref("c", ltx, "shorts"),
        _ref("d", ltx, "documentary"),
        _ref("e", ltx, "documentary"),
    )
    detail = catalog.type_detail("shorts", refs)
    assert [r["id"] for r in detail["references"]] == ["a", "c"]
    # "more like this": other clips made with the same models as this type's clips, never the ones already listed.
    assert {r["id"] for r in detail["more_like_this"]} == {"b", "d", "e"}


def test_type_with_no_clips_shows_empty_lists():
    detail = catalog.type_detail("faceless", ())
    assert detail["references"] == [] and detail["more_like_this"] == []


# ---------------------------------------------------------------- make-like prompts


def test_make_like_prompt_names_the_type_and_look_in_plain_words():
    out = catalog.make_like("shorts", topic="how bees make honey")
    assert out["type"] == "shorts" and out["template"] == "karaoke"
    assert "Short clip" in out["prompt"]
    assert "Karaoke" in out["prompt"]
    assert "how bees make honey" in out["prompt"]
    assert not JARGON.search(out["prompt"]), out["prompt"]


def test_make_like_without_a_topic_still_reads_as_a_sentence():
    out = catalog.make_like("explainer")
    assert "Explainer" in out["prompt"] and "your subject" in out["prompt"]
    assert not JARGON.search(out["prompt"])


def test_make_like_unknown_type_is_plain():
    with pytest.raises(KeyError, match="No style called"):
        catalog.make_like("nope")
