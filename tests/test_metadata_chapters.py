"""Transcript-grounded chapters and tags (UPS-684): YouTube's chapter rules, the 500-character tag budget, the offline
fallback, and the publish paths that send them. Every value must come from the job's own transcript."""

import json
import re

import httpx
from PIL import Image

from video_studio.config import Settings
from video_studio.metadata import Source, build_metadata, fallback_metadata, source_for, write_bundle
from video_studio.timeline import Asset, Caption, Provenance, Timeline, VisualClip

TOPICS = ["volcanoes", "glaciers", "rivers", "deserts", "forests", "oceans"]


def _segments(n: int = 60, step_ms: int = 4000) -> list[tuple[int, int, str]]:
    """A transcript of `n` cues, each `step_ms` long; every block of cues talks about one topic."""
    out = []
    for i in range(n):
        topic = TOPICS[(i * step_ms // 40_000) % len(TOPICS)]
        out.append((i * step_ms, (i + 1) * step_ms, f"Segment {i} explains how {topic} shape the land around them"))
    return out


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", text.lower()))


def _settings(**kw) -> Settings:
    return Settings(**{"metadata_llm": "off", **kw})


def _llm(replies: list) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        reply = replies.pop(0)
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})

    return httpx.Client(transport=httpx.MockTransport(handler))


def _source(duration_ms: int = 240_000, segments=None, sentences=None) -> Source:
    segs = _segments() if segments is None else segments
    return Source(
        title="Earth in motion",
        sentences=sentences if sentences is not None else [t for _, _, t in segs],
        search_terms=[],
        medical=False,
        segments=tuple(segs),
        duration_ms=duration_ms,
    )


# --- chapters -------------------------------------------------------------------------------------------------------


def test_chapters_start_at_zero_and_follow_youtube_rules():
    from video_studio.metadata import chapters_from

    segs = _segments()
    duration = 240_000
    chapters = chapters_from(segs, duration)
    assert len(chapters) >= 3
    assert chapters[0]["start_ms"] == 0
    starts = [c["start_ms"] for c in chapters]
    assert starts == sorted(set(starts))
    ends = starts[1:] + [duration]
    assert all(end - start >= 10_000 for start, end in zip(starts, ends, strict=True))


def test_chapter_titles_come_from_the_transcript_of_their_own_span():
    from video_studio.metadata import chapters_from

    segs = _segments()
    chapters = chapters_from(segs, 240_000)
    starts = [c["start_ms"] for c in chapters] + [240_000]
    for chapter, start, end in zip(chapters, starts, starts[1:], strict=False):
        spoken = _words(" ".join(t for s, _, t in segs if start <= s < end))
        title_words = _words(chapter["title"])
        assert title_words, "a chapter needs a title"
        assert title_words <= spoken, f"{chapter['title']!r} is not in its own part of the transcript"


def test_chapter_titles_name_what_is_distinctive_not_what_every_part_repeats():
    from video_studio.metadata import chapters_from

    segs = _segments()
    # "segment" and "explains" are in every part of this transcript, so they say nothing about any one chapter.
    titles = [c["title"].lower() for c in chapters_from(segs, 240_000)]
    assert titles and not any("segment" in t or "explains" in t for t in titles)
    assert {"volcanoes", "glaciers", "rivers"} & {w for t in titles for w in t.split()}


def test_short_video_gets_no_chapters():
    from video_studio.metadata import chapters_from

    assert chapters_from(_segments(n=6), 25_000) == []
    # Fallback metadata carries the same rule.
    assert fallback_metadata(_source(duration_ms=25_000, segments=_segments(n=6)))["chapters"] == []


def test_no_chapters_when_the_transcript_cannot_make_three_valid_ones():
    from video_studio.metadata import chapters_from

    assert chapters_from([(0, 60_000, "one long cue about glaciers")], 60_000) == []


def test_chapter_block_is_appended_to_the_publish_description():
    from video_studio.metadata import publish_description, publish_tags

    meta = {
        "description": "About volcanoes.",
        "chapters": [
            {"start_ms": 0, "title": "Magma Basics"},
            {"start_ms": 65_000, "title": "Eruption Stages"},
            {"start_ms": 130_000, "title": "Lava Flows"},
        ],
        "hashtags": ["#volcano"],
        "tags": ["volcanoes", "magma"],
    }
    assert publish_description(meta) == (
        "About volcanoes.\n\n00:00 Magma Basics\n01:05 Eruption Stages\n02:10 Lava Flows"
    )
    assert publish_tags(meta) == ["volcanoes", "magma"]
    # A job without transcript tags keeps its hashtags as tags, and without chapters the description is unchanged.
    assert publish_tags({"hashtags": ["#coffee"]}) == ["coffee"]
    assert publish_description({"description": "Plain."}) == "Plain."


# --- tags -----------------------------------------------------------------------------------------------------------


def test_tags_are_ranked_by_transcript_frequency_and_deduplicated():
    from video_studio.metadata import transcript_tags

    text = "Coffee coffee coffee tea tea roasting the and of coffee"
    tags = transcript_tags(text, title="")
    assert tags[:3] == ["coffee", "tea", "roasting"]
    assert len({t.lower() for t in tags}) == len(tags)
    assert not {"the", "and", "of"} & set(tags)
    assert all(t == t.lower() and " " not in t and not t.startswith("#") for t in tags)


def test_tags_stay_inside_youtube_500_character_budget():
    from video_studio.metadata import transcript_tags

    # Five hundred distinct words, each long enough that the list would overflow the budget without a cap.
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    words = ["w" + "".join(alphabet[(i // 26**k) % 26] for k in range(6)) for i in range(500)]
    tags = transcript_tags(" ".join(words), title="Unique")
    assert len(tags) > 10
    assert len(",".join(tags)) <= 500
    assert set(tags) <= set(words) | {"unique"}


def test_tags_respect_the_limit_argument_and_are_empty_without_words():
    from video_studio.metadata import transcript_tags

    assert transcript_tags("", title="") == []
    assert transcript_tags("glaciers glaciers rivers", title="", limit=10) == ["glaciers"]


def test_medical_tags_drop_words_the_research_rules_forbid():
    from video_studio.metadata import transcript_tags
    from video_studio.research.rules import sentence_violations

    tags = transcript_tags("This cures cancer overnight. Rivers flow downhill.", title="", medical=True)
    assert "cures" not in tags  # an absolute claim the research rules forbid
    assert all(not sentence_violations(t) for t in tags)
    assert "rivers" in tags
    # The same transcript without the medical flag keeps the word: the filter is what removes it.
    assert "cures" in transcript_tags("This cures cancer overnight.", title="")


# --- fallback and LLM path ----------------------------------------------------------------------------------------


def test_fallback_tags_and_chapters_are_deterministic():
    src = _source()
    first = fallback_metadata(src)
    assert first == fallback_metadata(src)
    assert first["chapters"] and first["tags"]
    # Words every cue repeats are filler, not search terms.
    assert "segment" not in first["tags"] and "explains" not in first["tags"]
    assert build_metadata(src, _settings()) == {
        **first,
        "source": "fallback",
        "medical": False,
    }


def test_llm_text_keeps_the_transcript_chapters_and_tags():
    src = _source()
    base = fallback_metadata(src)
    reply = {
        "title": "Why the land keeps moving",
        "description": "Rivers and glaciers reshape the land.",
        "hashtags": ["#rivers", "#glaciers", "#land"],
    }
    meta = build_metadata(
        src,
        _settings(metadata_llm="auto", script_provider="openrouter", openrouter_api_key="k", openrouter_model="m"),
        _llm([reply]),
    )
    assert meta["source"] == "llm"
    assert meta["chapters"] == base["chapters"]
    assert meta["tags"] == base["tags"]


def test_bad_llm_reply_still_has_transcript_chapters_and_tags():
    src = _source()
    base = fallback_metadata(src)
    meta = build_metadata(
        src,
        _settings(metadata_llm="auto", script_provider="openrouter", openrouter_api_key="k", openrouter_model="m"),
        _llm(["not json at all"]),
    )
    assert meta["source"] == "fallback" and "llm_rejected" in meta
    assert meta["chapters"] == base["chapters"] and meta["tags"] == base["tags"]


# --- the publish path -----------------------------------------------------------------------------------------------


def _prov() -> Provenance:
    return Provenance(source="test", license="generated")


def test_write_bundle_takes_chapters_and_tags_from_the_video_captions(tmp_path):
    (tmp_path / "media").mkdir()
    Image.new("RGB", (720, 1280), (30, 90, 160)).save(tmp_path / "media" / "v0.png")
    segs = _segments(n=60)
    tl = Timeline(
        duration_ms=240_000,
        assets=[Asset(id="visual_00", kind="image", path="media/v0.png", sha256="0" * 64, provenance=_prov())],
        items=[VisualClip(asset_id="visual_00", start_ms=0, duration_ms=240_000)]
        + [Caption(text=t, start_ms=s, duration_ms=e - s) for s, e, t in segs],
    )
    (tmp_path / "timeline.json").write_text(tl.model_dump_json())
    src = source_for(tmp_path, tl)
    assert len(src.segments) == len(segs) and src.duration_ms == 240_000

    write_bundle(tmp_path, _settings())
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert meta["chapters"][0]["start_ms"] == 0 and len(meta["chapters"]) >= 3
    assert meta["tags"] and all(t in _words(" ".join(t for _, _, t in segs)) for t in meta["tags"])
    assert len(",".join(meta["tags"])) <= 500


def test_publish_fields_puts_chapters_in_the_description(tmp_path):
    import argparse

    from video_studio.cli import publish_fields

    meta = {
        "title": "Earth",
        "description": "About land.",
        "hashtags": ["#land"],
        "chapters": [
            {"start_ms": 0, "title": "Rivers"},
            {"start_ms": 30_000, "title": "Glaciers"},
            {"start_ms": 60_000, "title": "Deserts"},
        ],
        "tags": ["rivers", "glaciers"],
    }
    args = argparse.Namespace(title=None, description=None, tag=None)
    title, description, tags = publish_fields({"topic": "earth"}, meta, args)
    assert title == "Earth"
    assert description == "About land.\n\n00:00 Rivers\n00:30 Glaciers\n01:00 Deserts\n\n#land"
    assert tags == ["rivers", "glaciers"]


def test_empty_transcript_tags_never_fall_back_to_padded_or_llm_hashtags():
    import argparse

    from video_studio.cli import publish_fields
    from video_studio.metadata import publish_tags

    stop_only = Source(
        title="How it works",
        sentences=["Here is what you need to know."],
        search_terms=[],
        medical=False,
        segments=((0, 4000, "Here is what you need to know."),),
        duration_ms=4000,
    )
    meta = fallback_metadata(stop_only)
    assert meta["tags"] == []
    assert meta["hashtags"] == ["#works", "#shorts", "#video"]
    assert publish_tags(meta) == []
    args = argparse.Namespace(title=None, description=None, tag=None)
    assert publish_fields({"topic": "works"}, meta, args)[2] == []

    # Pure _PAD_TAGS case (no title words either): hashtags are ["#shorts", "#video", "#clip"], tags stay [].
    pure_pad = fallback_metadata(
        Source(
            title="",
            sentences=["Here is what you need to know."],
            search_terms=[],
            medical=False,
            segments=((0, 4000, "Here is what you need to know."),),
            duration_ms=4000,
        )
    )
    assert pure_pad["hashtags"] == ["#shorts", "#video", "#clip"]
    assert pure_pad["tags"] == [] and publish_tags(pure_pad) == []

    reply = {
        "title": "Quick note",
        "description": "Here is what you need to know.",
        "hashtags": ["#know", "#quick", "#note"],
    }
    llm_meta = build_metadata(
        stop_only,
        _settings(metadata_llm="auto", script_provider="openrouter", openrouter_api_key="k", openrouter_model="m"),
        _llm([reply]),
    )
    assert llm_meta["source"] == "llm" and llm_meta["tags"] == []
    assert publish_tags(llm_meta) == []


def test_unspoken_title_words_and_captionless_scripts_never_enter_tags():
    from video_studio.metadata import publish_tags, transcript_tags

    tags = transcript_tags("Rivers carve deep valleys.", title="Quantum Teleportation")
    assert set(tags) == {"rivers", "carve", "deep", "valleys"}
    assert transcript_tags("", title="Quantum Teleportation") == []

    # Spoken words that also appear in the title still get boosted ahead of other spoken words.
    boosted = transcript_tags("Rivers flow fast. Valleys stay green.", title="Green Valleys")
    assert boosted[:2] == ["valleys", "green"]

    no_caps = Source(
        title="Coffee roasting",
        sentences=["Coffee roasting turns green beans brown."],
        search_terms=["coffee beans"],
        medical=False,
        segments=(),
        duration_ms=45_000,
    )
    meta = fallback_metadata(no_caps)
    assert meta["tags"] == [] and meta["chapters"] == []
    assert publish_tags(meta) == []


def test_write_bundle_recomputes_tags_and_chapters_for_edited_or_translated_child(tmp_path):
    import os

    parent = tmp_path / "parent"
    (parent / "media").mkdir(parents=True)
    Image.new("RGB", (720, 1280), (30, 90, 160)).save(parent / "media" / "v0.png")
    en_cues = [
        (0, 15_000, "Volcanoes erupt hot magma"),
        (15_000, 30_000, "Glaciers carve deep valleys"),
        (30_000, 45_000, "Rivers carry fertile silt"),
    ]
    parent_tl = Timeline(
        duration_ms=45_000,
        assets=[Asset(id="visual_00", kind="image", path="media/v0.png", sha256="0" * 64, provenance=_prov())],
        items=[VisualClip(asset_id="visual_00", start_ms=0, duration_ms=45_000)]
        + [Caption(text=t, start_ms=s, duration_ms=e - s) for s, e, t in en_cues],
    )
    (parent / "timeline.json").write_text(parent_tl.model_dump_json())
    (parent / "script.json").write_text(
        json.dumps(
            {
                "title": "Volcanoes and Glaciers",
                "sentences": [t + "." for _, _, t in en_cues],
                "search_terms": ["volcanoes"],
            }
        )
    )
    reply = {
        "title": "Forces shaping land",
        "description": "Volcanoes, glaciers and rivers reshape the earth.",
        "hashtags": ["#volcanoes", "#glaciers", "#rivers"],
    }
    llm_cfg = _settings(metadata_llm="auto", script_provider="openrouter", openrouter_api_key="k", openrouter_model="m")
    write_bundle(parent, llm_cfg, _llm([reply]))
    parent_snapshot = json.loads((parent / "metadata.json").read_text())

    # Simulate _derive_job (_EDIT_REUSE): hardlink script.json, metadata.json and media, without cover.jpg.
    child = tmp_path / "child"
    (child / "media").mkdir(parents=True)
    os.link(parent / "media" / "v0.png", child / "media" / "v0.png")
    os.link(parent / "script.json", child / "script.json")
    os.link(parent / "metadata.json", child / "metadata.json")
    es_cues = [
        (0, 18_000, "Volcanes expulsan roca fundida"),
        (18_000, 32_000, "Glaciares tallan valles hondos"),
        (32_000, 45_000, "Arroyos llevan arena limpia"),
    ]
    child_tl = Timeline(
        duration_ms=45_000,
        assets=[Asset(id="visual_00", kind="image", path="media/v0.png", sha256="0" * 64, provenance=_prov())],
        items=[VisualClip(asset_id="visual_00", start_ms=0, duration_ms=45_000)]
        + [Caption(text=t, start_ms=s, duration_ms=e - s) for s, e, t in es_cues],
    )
    (child / "timeline.json").write_text(child_tl.model_dump_json())

    # Empty reply list proves write_bundle makes no second LLM call on the child.
    write_bundle(child, llm_cfg, _llm([]))
    child_meta = json.loads((child / "metadata.json").read_text())
    es_vocab = _words(" ".join(t for _, _, t in es_cues))
    assert child_meta["title"] == "Forces shaping land" and child_meta["source"] == "llm"
    assert child_meta["tags"] and set(child_meta["tags"]) <= es_vocab
    assert [c["start_ms"] for c in child_meta["chapters"]] == [0, 18_000, 32_000]
    assert all(_words(c["title"]) <= es_vocab for c in child_meta["chapters"])
    assert (child / "cover.jpg").is_file()
    # Hardlinked parent metadata.json was not mutated.
    assert json.loads((parent / "metadata.json").read_text()) == parent_snapshot


def test_medical_chapters_and_tags_block_multiword_rule_phrases():
    from video_studio.metadata import chapters_from, publish_description, transcript_tags
    from video_studio.research.rules import sentence_violations

    only_violations = [
        (0, 15_000, "Five milligrams"),
        (15_000, 30_000, "Completely safe"),
        (30_000, 45_000, "Daily shots buy online"),
    ]
    assert chapters_from(only_violations, 45_000, medical=True) == []
    assert transcript_tags([t for _, _, t in only_violations], title="", medical=True) == []

    mixed = [
        (0, 15_000, "Five milligrams peptide tissue"),
        (15_000, 30_000, "Completely safe animal cartilage"),
        (30_000, 45_000, "Daily shots buy online tendon"),
    ]
    chapters = chapters_from(mixed, 45_000, medical=True)
    assert len(chapters) == 3
    assert all(not sentence_violations(c["title"]) for c in chapters)

    # Non-adjacent words ("Five ... Milligrams") whose filler neighbours repeat across chapters (idf == 0).
    non_adjacent = [
        (0, 15_000, "Five rat studies measured milligrams carefully"),
        (15_000, 30_000, "Rat studies measured peptide stability"),
        (30_000, 45_000, "Rat studies measured tendon recovery"),
    ]
    synth = chapters_from(non_adjacent, 45_000, medical=True)
    assert len(synth) == 3
    assert all(not sentence_violations(c["title"]) for c in synth)

    # Defense-in-depth at publish boundary on medical metadata.
    forged = {
        "description": "Checked summary.",
        "medical": True,
        "chapters": [
            {"start_ms": 0, "title": "Five Milligrams"},
            {"start_ms": 15_000, "title": "Completely Safe"},
            {"start_ms": 30_000, "title": "Daily Shots"},
        ],
    }
    assert publish_description(forged) == "Checked summary."


def test_publish_description_caps_at_5000_chars_and_validates_chapters():
    from video_studio.metadata import publish_description

    chapters = [
        {"start_ms": 0, "title": "Magma Basics"},
        {"start_ms": 65_000, "title": "Eruption Stages"},
        {"start_ms": 130_000, "title": "Lava Flows"},
    ]
    near_limit = {"description": ("word " * 996).strip(), "chapters": chapters}
    desc = publish_description(near_limit)
    assert len(desc) <= 5000
    assert desc.endswith("00:00 Magma Basics\n01:05 Eruption Stages\n02:10 Lava Flows")

    # Reject bool start_ms, <10s spacing, and non-monotonic timestamps.
    assert (
        publish_description(
            {
                "description": "Body.",
                "chapters": [
                    {"start_ms": False, "title": "BoolZero"},
                    {"start_ms": 15_000, "title": "Two"},
                    {"start_ms": 30_000, "title": "Three"},
                ],
            }
        )
        == "Body."
    )
    assert (
        publish_description(
            {
                "description": "Body.",
                "chapters": [
                    {"start_ms": 0, "title": "Zero"},
                    {"start_ms": 1_000, "title": "OneSec"},
                    {"start_ms": 2_000, "title": "TwoSec"},
                ],
            }
        )
        == "Body."
    )
    assert (
        publish_description(
            {
                "description": "Body.",
                "chapters": [
                    {"start_ms": 0, "title": "Zero"},
                    {"start_ms": 30_000, "title": "Thirty"},
                    {"start_ms": 20_000, "title": "Twenty"},
                ],
            }
        )
        == "Body."
    )


def test_publish_tags_enforces_limits_and_empty_description_keeps_chapters():
    import argparse

    from video_studio.cli import publish_fields
    from video_studio.metadata import publish_tags

    many = [f"keyword{i:02d}long" for i in range(50)]
    got = publish_tags({"tags": many})
    assert len(got) <= 30 and len(",".join(got)) <= 500
    assert publish_tags({"tags": [False, None, 123, "rivers", "RIVERS", "#glaciers"]}) == ["rivers", "glaciers"]

    meta = {
        "title": "Earth",
        "description": "",
        "hashtags": ["#land"],
        "chapters": [
            {"start_ms": 0, "title": "Rivers"},
            {"start_ms": 30_000, "title": "Glaciers"},
            {"start_ms": 60_000, "title": "Deserts"},
        ],
        "tags": ["rivers"],
    }
    args = argparse.Namespace(title=None, description=None, tag=None)
    title, description, tags = publish_fields({"topic": "earth"}, meta, args)
    assert title == "Earth"
    assert description == "00:00 Rivers\n00:30 Glaciers\n01:00 Deserts\n\n#land"
    assert tags == ["rivers"]
