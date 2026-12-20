"""Text-based editing: word operations make a cut, the cut gives the edited transcript, the diff says what moved."""

import json

import pytest
from pydantic import ValidationError

from video_studio.edit_ops import Edl, Segment, Word, snap_edl
from video_studio.studio import textedit as te
from video_studio.studio import transcript as tr

# Twelve words, 400 ms each with a 100 ms gap, so word i starts at 500 * i. A 2 s pause follows word 5.
_TEXTS = "so um we start here. then um we finish with this point".split()
DURATION = 8000


def _words() -> list[Word]:
    out, t = [], 0
    for i, text in enumerate(_TEXTS):
        out.append(Word(text, t, t + 400))
        t += 500 + (2000 if i == 4 else 0)
    return out


def _ops(*raw: dict):
    return te.TextEditRequest.model_validate({"ops": list(raw)}).ops


def _apply(*raw: dict, current=None):
    return te.apply_ops(_ops(*raw), _words(), current, DURATION)


def _spoken(edl) -> str:
    return " ".join(w.text for _, w in tr.edited_words(edl, _words()))


def test_deleting_words_cuts_to_the_middle_of_the_silence_on_each_side():
    edl = _apply({"op": "delete_words", "from_word": 1, "to_word": 1})
    assert _spoken(edl) == "so we start here. then um we finish with this point"
    first, second = edl.segments[:2]
    assert first.src_end_ms == 450  # half way between word 0 (ends 400) and word 1 (starts 500)
    assert second.src_start_ms == 950  # half way between word 1 (ends 900) and word 2 (starts 1000)
    assert edl.duration_ms == DURATION - 500


def test_the_first_and_last_words_cut_to_the_ends_of_the_media():
    start = _apply({"op": "delete_words", "from_word": 0, "to_word": 0})
    assert start.segments[0].src_start_ms == 450
    end = _apply({"op": "delete_words", "from_word": 11, "to_word": 11})
    assert end.segments[-1].src_end_ms < DURATION


def test_keep_words_cuts_everything_else():
    edl = _apply({"op": "keep_words", "from_word": 2, "to_word": 4})
    assert _spoken(edl) == "we start here."
    assert len(edl.segments) == 1


def test_ranges_are_in_source_milliseconds():
    edl = _apply({"op": "delete_range", "start_ms": 1000, "end_ms": 2000})
    assert edl.duration_ms == DURATION - 1000
    kept = _apply({"op": "keep_range", "start_ms": 1000, "end_ms": 2000})
    assert kept.duration_ms == 1000


def test_operations_name_source_words_so_an_earlier_edit_does_not_shift_them():
    both = _apply(
        {"op": "delete_words", "from_word": 1, "to_word": 1},
        {"op": "delete_words", "from_word": 6, "to_word": 6},
    )
    assert _spoken(both) == "so we start here. then we finish with this point"
    again = _apply(
        {"op": "delete_words", "from_word": 6, "to_word": 6},
        current=_apply({"op": "delete_words", "from_word": 1, "to_word": 1}),
    )
    assert _spoken(again) == _spoken(both)


def test_move_words_reorders_and_keeps_every_word():
    edl = _apply({"op": "move_words", "from_word": 7, "to_word": 11, "before_word": 0})
    assert _spoken(edl) == "we finish with this point so um we start here. then um"
    assert edl.duration_ms == DURATION
    assert [s.out_start_ms for s in edl.segments] == sorted(s.out_start_ms for s in edl.segments)
    assert edl.segments[0].src_start_ms > edl.segments[1].src_start_ms


def test_move_words_to_the_end_when_no_target_is_given():
    edl = _apply({"op": "move_words", "from_word": 0, "to_word": 1})
    assert _spoken(edl) == "we start here. then um we finish with this point so um"


def test_repeated_moves_insert_before_target_in_playback_order():
    edl = _apply(
        {"op": "move_words", "from_word": 3, "to_word": 3, "before_word": 1},
        {"op": "move_words", "from_word": 0, "to_word": 0, "before_word": 2},
    )
    assert tr.edited_indices(edl, _words()) == [3, 1, 0, 2, 4, 5, 6, 7, 8, 9, 10, 11]
    assert edl.duration_ms == DURATION
    snapped = snap_edl(edl, 25)
    assert tr.edited_indices(snapped, _words()) == [3, 1, 0, 2, 4, 5, 6, 7, 8, 9, 10, 11]
    assert abs(snapped.duration_ms - DURATION) <= 80


def test_move_before_cut_word_is_refused():
    with pytest.raises(ValueError, match="before_word is not in the current cut"):
        _apply(
            {"op": "delete_words", "from_word": 2, "to_word": 2},
            {"op": "move_words", "from_word": 0, "to_word": 0, "before_word": 2},
        )


def test_frame_snapping_keeps_a_single_frame_at_30_fps():
    edl = Edl(1000, (Segment(0, 33, 0), Segment(100, 200, 33)), ())
    snapped = snap_edl(edl, 30)
    assert [(s.src_start_ms, s.src_end_ms) for s in snapped.segments] == [(0, 33), (100, 200)]


def test_move_into_itself_is_refused():
    with pytest.raises(ValueError, match="inside the words being moved"):
        _apply({"op": "move_words", "from_word": 2, "to_word": 4, "before_word": 3})


def test_remove_fillers_takes_only_filler_words_and_any_named_extra():
    edl = _apply({"op": "remove_fillers"})
    assert _spoken(edl) == "so we start here. then we finish with this point"
    extra = _apply({"op": "remove_fillers", "words": ["So", "then"]})
    assert _spoken(extra) == "we start here. we finish with this point"


def test_remove_silences_shortens_a_long_pause_and_leaves_short_gaps():
    edl = _apply({"op": "remove_silences", "min_silence_ms": 700, "keep_ms": 200})
    assert edl.duration_ms == DURATION - (2100 - 200)
    assert _spoken(edl) == " ".join(_TEXTS)


def test_remove_silences_ignores_gaps_beside_cut_words():
    cut = _apply({"op": "delete_words", "from_word": 5, "to_word": 5})
    again = _apply({"op": "remove_silences", "min_silence_ms": 700, "keep_ms": 200}, current=cut)
    assert again.duration_ms <= cut.duration_ms


def test_reset_puts_the_whole_source_back():
    cut = _apply({"op": "delete_words", "from_word": 1, "to_word": 3})
    assert _apply({"op": "reset"}, current=cut).duration_ms == DURATION


def test_the_edl_is_contiguous_in_output_time_and_removals_fill_the_gaps():
    edl = _apply(
        {"op": "delete_words", "from_word": 1, "to_word": 1}, {"op": "delete_words", "from_word": 8, "to_word": 8}
    )
    out = 0
    for s in edl.segments:
        assert s.out_start_ms == out
        out += s.duration_ms
    assert out == edl.duration_ms
    assert edl.duration_ms + sum(r.end_ms - r.start_ms for r in edl.removals) == DURATION


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"op": "delete_words", "from_word": 0, "to_word": 99}, "word 99 does not exist"),
        ({"op": "move_words", "from_word": 0, "to_word": 1, "before_word": 50}, "word 50 does not exist"),
    ],
)
def test_a_word_that_does_not_exist_is_named(raw, message):
    with pytest.raises(ValueError, match=message):
        _apply(raw)


def test_cutting_everything_is_refused():
    with pytest.raises(ValueError, match="cut everything"):
        _apply({"op": "delete_range", "start_ms": 0, "end_ms": DURATION})


@pytest.mark.parametrize(
    "raw",
    [
        {"op": "delete_words", "from_word": 3, "to_word": 1},
        {"op": "delete_range", "start_ms": 5, "end_ms": 5},
        {"op": "remove_silences", "min_silence_ms": 300, "keep_ms": 300},
        {"op": "delete_words", "from_word": 0, "to_word": 1, "surprise": True},
        {"op": "rotate"},
    ],
)
def test_bad_operations_do_not_validate(raw):
    with pytest.raises(ValidationError):
        te.TextEditRequest.model_validate({"ops": [raw]})


def test_describe_lists_removed_runs_with_their_words_and_times():
    before = te.whole(DURATION)
    after = te.apply_ops(_ops({"op": "remove_fillers"}), _words(), None, DURATION)
    diff = te.describe(_words(), before, after)
    assert [(r["from_word"], r["to_word"], r["text"]) for r in diff["removed"]] == [(1, 1, "um"), (6, 6, "um")]
    assert diff["restored"] == [] and diff["order_changed"] is False
    assert diff["changed_ms"] == -1000 and diff["words_after"] == 10


def test_describe_reports_a_new_order():
    after = _apply({"op": "move_words", "from_word": 7, "to_word": 11, "before_word": 0})
    diff = te.describe(_words(), te.whole(DURATION), after)
    assert diff["order_changed"] is True and diff["removed"] == []
    assert diff["order"][0] == {"from_word": 7, "to_word": 11}


def test_describe_reports_words_put_back():
    cut = _apply({"op": "delete_words", "from_word": 2, "to_word": 3})
    diff = te.describe(_words(), cut, te.whole(DURATION))
    assert [(r["from_word"], r["to_word"]) for r in diff["restored"]] == [(2, 3)]


def test_edited_words_are_retimed_to_the_output():
    edl = _apply({"op": "delete_words", "from_word": 0, "to_word": 1})
    words = tr.edited_words(edl, _words())
    assert words[0][1].text == "we" and words[0][1].start_ms < 100
    assert all(a[1].end_ms <= b[1].start_ms for a, b in zip(words, words[1:], strict=False))


def test_transcript_formats():
    transcript = tr.Transcript(tuple(_words()), "en", "base")
    txt, _ = tr.render(transcript, "txt")
    assert txt.startswith("so um we start here.") and "\n\n" in txt  # the 2 s pause starts a paragraph
    srt, ctype = tr.render(transcript, "srt")
    assert srt.startswith("1\n00:00:00,000 --> ") and ctype == "application/x-subrip"
    vtt, _ = tr.render(transcript, "vtt")
    assert vtt.startswith("WEBVTT\n\n00:00:00.000 --> ")
    data = json.loads(tr.render(transcript, "json")[0])
    assert data["words"][1] == {"index": 1, "text": "um", "start_ms": 500, "end_ms": 900}
    assert data["edited"] is False


def test_an_edited_transcript_keeps_source_numbers_and_output_times():
    edl = _apply({"op": "remove_fillers"})
    data = json.loads(tr.render(tr.Transcript(tuple(_words())), "json", edl)[0])
    assert data["edited"] is True
    assert [w["index"] for w in data["words"]][:3] == [0, 2, 3]
    assert data["duration_ms"] == data["words"][-1]["end_ms"] <= edl.duration_ms


def test_transcript_round_trips_through_json():
    transcript = tr.Transcript(tuple(_words()), "en", "base")
    assert tr.Transcript.from_json(json.loads(json.dumps(transcript.to_json()))) == transcript


def test_unknown_format_is_refused():
    with pytest.raises(ValueError, match="unknown format"):
        tr.render(tr.Transcript(tuple(_words())), "docx")


def test_cues_break_at_sentence_ends_and_long_pauses():
    cues = tr.cues(_words())
    assert cues[0][2] == "so um we start here."
    assert all(len(text) <= tr.MAX_CUE_CHARS + 10 for _, _, text in cues)
