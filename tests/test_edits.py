"""Tests for caption edits on a canonical Timeline."""

import pytest
from pydantic import ValidationError

from video_studio.edits import CaptionEdit, EditRequest, apply_edits
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    Provenance,
    Timeline,
    VisualClip,
)


def _asset(asset_id: str, kind: str) -> Asset:
    return Asset(
        id=asset_id,
        kind=kind,
        path=f"/srv/assets/{asset_id}",
        sha256="a" * 64,
        provenance=Provenance(source="unit-test", license="CC0-1.0"),
    )


def _timeline() -> Timeline:
    """Three captions stored out of chronological order, proving that edit
    indexes follow tl.captions() (sorted) order, not raw item order."""
    return Timeline(
        duration_ms=10_000,
        assets=[_asset("bg", "image"), _asset("voice", "audio")],
        items=[
            Caption(text="third caption", start_ms=5_500, duration_ms=2_000),
            VisualClip(asset_id="bg", start_ms=0, duration_ms=10_000),
            Caption(text="first caption", start_ms=0, duration_ms=2_000),
            AudioClip(asset_id="voice", start_ms=0, duration_ms=10_000),
            Caption(text="second caption", start_ms=2_000, duration_ms=3_000),
        ],
    )


def test_text_edit_updates_only_the_targeted_caption():
    tl = _timeline()
    req = EditRequest(captions=[CaptionEdit(index=1, text="  brand   new\twords  ")])
    out = apply_edits(tl, req)

    caps = out.captions()
    assert caps[1].text == "brand new words"  # whitespace collapsed
    assert caps[0].text == "first caption"
    assert caps[2].text == "third caption"
    assert (caps[1].start_ms, caps[1].duration_ms) == (2_000, 3_000)
    # Item positions are preserved; only the edited caption changed.
    assert out.items[4].text == "brand new words"
    assert out.items[0].text == "third caption"
    assert out.items[2].text == "first caption"

    # Everything outside the edited text carries over unchanged.
    assert out is not tl
    assert out.assets == tl.assets
    assert out.visuals() == tl.visuals()
    assert out.audio() == tl.audio()
    assert out.caption_style == tl.caption_style
    assert (out.width, out.height, out.fps, out.duration_ms) == (
        tl.width,
        tl.height,
        tl.fps,
        tl.duration_ms,
    )


def test_retime_moves_and_resizes_captions():
    tl = _timeline()
    req = EditRequest(
        captions=[
            CaptionEdit(index=2, start_ms=5_100),  # start only, duration kept
            CaptionEdit(index=0, duration_ms=1_500),  # duration only, start kept
        ]
    )
    out = apply_edits(tl, req)

    caps = out.captions()
    assert (caps[0].start_ms, caps[0].duration_ms) == (0, 1_500)
    assert caps[0].text == "first caption"
    assert (caps[2].start_ms, caps[2].duration_ms) == (5_100, 2_000)
    assert caps[2].text == "third caption"
    assert (caps[1].start_ms, caps[1].duration_ms) == (2_000, 3_000)


def test_caption_style_is_replaced_when_given():
    tl = _timeline()
    style = CaptionStyle(font_size=120, text_color="#00FF00", box_color=None, y_ratio=0.4)
    out = apply_edits(
        tl, EditRequest(captions=[CaptionEdit(index=0, text="hi")], caption_style=style)
    )
    assert out.caption_style == style
    assert tl.caption_style == CaptionStyle()  # input keeps the default style


def test_input_timeline_is_not_mutated():
    tl = _timeline()
    snapshot = tl.model_dump()
    req = EditRequest(
        captions=[CaptionEdit(index=1, text="changed", start_ms=2_500, duration_ms=100)],
        caption_style=CaptionStyle(font_size=42),
    )
    apply_edits(tl, req)
    assert tl.model_dump() == snapshot


def test_unknown_caption_index_is_rejected():
    tl = _timeline()
    with pytest.raises(ValueError, match="index 3"):
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=3, text="ghost")]))
    with pytest.raises(ValueError, match="index 99"):
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=99, start_ms=10)]))


def test_timeline_without_captions_rejects_any_index():
    tl = Timeline(
        duration_ms=1_000,
        assets=[_asset("bg", "image")],
        items=[VisualClip(asset_id="bg", start_ms=0, duration_ms=1_000)],
    )
    with pytest.raises(ValueError, match="unknown caption index 0"):
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=0, text="nope")]))


def test_edit_may_not_create_overlapping_captions():
    tl = _timeline()
    # Moving a later caption on top of its predecessor...
    with pytest.raises(ValueError, match="overlap") as excinfo:
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=2, start_ms=4_900)]))
    assert "1" in str(excinfo.value) and "2" in str(excinfo.value)
    # ... or stretching an earlier caption into its successor.
    with pytest.raises(ValueError, match="overlap"):
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=0, duration_ms=2_500)]))


def test_edit_may_not_overrun_timeline_duration():
    tl = _timeline()
    with pytest.raises(ValueError, match="index 2"):
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=2, duration_ms=5_000)]))
    # Ending exactly at the timeline duration is allowed.
    out = apply_edits(tl, EditRequest(captions=[CaptionEdit(index=2, duration_ms=4_500)]))
    cap = out.captions()[2]
    assert cap.start_ms + cap.duration_ms == tl.duration_ms


def test_negative_start_ms_is_rejected():
    tl = _timeline()
    with pytest.raises(ValueError, match="index 1"):
        apply_edits(tl, EditRequest(captions=[CaptionEdit(index=1, start_ms=-1)]))


def test_duplicate_indexes_are_rejected():
    with pytest.raises(ValidationError, match="duplicate"):
        EditRequest(
            captions=[
                CaptionEdit(index=1, text="a"),
                CaptionEdit(index=2, start_ms=0),
                CaptionEdit(index=1, duration_ms=10),
            ]
        )


def test_empty_edit_request_is_rejected():
    with pytest.raises(ValidationError):
        EditRequest(captions=[])


def test_caption_edit_with_no_changes_is_rejected():
    with pytest.raises(ValidationError, match="at least one"):
        CaptionEdit(index=0)


def test_caption_edit_field_constraints():
    with pytest.raises(ValidationError):
        CaptionEdit(index=-1, text="x")
    with pytest.raises(ValidationError):
        CaptionEdit(index=0, duration_ms=0)
    with pytest.raises(ValidationError):
        CaptionEdit(index=0, text="x" * 201)
    with pytest.raises(ValidationError):
        CaptionEdit(index=0, text="   ")  # collapses to empty
    # 200 characters after collapse is accepted, with padding stripped.
    edit = CaptionEdit(index=0, text="  " + "y" * 200 + "  ")
    assert edit.text == "y" * 200


def test_result_passes_timeline_validation():
    tl = _timeline()
    out = apply_edits(tl, EditRequest(captions=[CaptionEdit(index=1, text="validated")]))
    replay = Timeline.model_validate(out.model_dump())
    assert replay == out
    assert replay.captions()[1].text == "validated"
