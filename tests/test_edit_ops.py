import random

import pytest

from video_studio.edit_ops import (
    ZOOM_STYLES,
    CutOptions,
    Edl,
    Removal,
    Segment,
    Word,
    _complement,
    build_edl,
    detect_min_s,
    find_retakes,
    is_filler,
    pace_options,
    parse_silencedetect,
    plan_zooms,
    remap_words,
    snap_edl,
    to_output_ms,
    zoom_expression,
)


def test_snap_recomputes_removals_for_reordered_segments_and_preserves_reasons():
    edl = Edl(
        10_000,
        (Segment(4000, 5000, 0), Segment(1010, 2020, 1000)),
        (
            Removal(0, 1010, "lead"),
            Removal(1010, 2020, "filler"),
            Removal(2020, 4000, "silence"),
            Removal(5000, 10_000, "tail"),
        ),
    )
    snapped = snap_edl(edl, 25)
    assert [(s.src_start_ms, s.src_end_ms) for s in snapped.segments] == [(4000, 5000), (1000, 2000)]
    assert snapped.removals == (
        Removal(0, 1000, "lead"),
        Removal(2000, 2020, "filler"),
        Removal(2020, 4000, "silence"),
        Removal(5000, 10_000, "tail"),
    )


def test_snap_preserves_adjacent_removal_reasons():
    edl = Edl(
        2000,
        (Segment(0, 1000, 0), Segment(1200, 2000, 1000)),
        (Removal(1000, 1100, "filler"), Removal(1100, 1200, "silence")),
    )
    assert snap_edl(edl, 25).removals == edl.removals


def test_removal_complement_matches_per_millisecond_reference():
    rng = random.Random(17)  # noqa: S311 -- deterministic test data
    for _ in range(200):
        duration = 40
        kept = [(rng.randrange(-5, 46), rng.randrange(-5, 46)) for _ in range(6)]
        old = [Removal(rng.randrange(-5, 46), rng.randrange(-5, 46), str(i)) for i in range(6)]
        actual = _complement(duration, kept, old)
        for ms in range(duration):
            expected = (
                None
                if any(a <= ms < b for a, b in kept)
                else next((r.reason for r in old if r.start_ms <= ms < r.end_ms), "snap")
            )
            matching = [r.reason for r in actual if r.start_ms <= ms < r.end_ms]
            assert matching == ([] if expected is None else [expected])


def test_snap_labels_newly_uncovered_source_and_preserves_fallback():
    edl = Edl(10_000, (Segment(1010, 2020, 0),), (Removal(0, 1010, "lead"), Removal(2020, 10_000, "tail")))
    assert snap_edl(edl, 25).removals == (
        Removal(0, 1000, "lead"),
        Removal(2000, 2020, "snap"),
        Removal(2020, 10_000, "tail"),
    )
    tiny = Edl(3000, (Segment(1001, 1010, 0),), ())
    snapped = snap_edl(tiny, 30)
    assert snapped.segments == tiny.segments
    assert snapped.removals == (Removal(0, 1001, "snap"), Removal(1010, 3000, "snap"))


def w(text, a, b):
    return Word(text, a, b)


SILENCEDETECT_LOG = """
[silencedetect @ 0x1] silence_start: 1.5
[silencedetect @ 0x1] silence_end: 2.5 | silence_duration: 1
[silencedetect @ 0x1] silence_start: -0.002
[silencedetect @ 0x1] silence_end: 0.3 | silence_duration: 0.302
size=N/A time=00:00:04.00
[silencedetect @ 0x1] silence_start: 3.9
"""


def test_parse_silencedetect_pairs_starts_and_ends_and_runs_open_silence_to_the_end():
    assert parse_silencedetect(SILENCEDETECT_LOG, 4000) == [(1500, 2500), (0, 300), (3900, 4000)]


def test_parse_silencedetect_clamps_and_ignores_garbage():
    assert parse_silencedetect("silence_end: 2.0\nnothing here", 1000) == []
    assert parse_silencedetect("silence_start: 0.5\nsilence_end: 9.0", 1000) == [(500, 1000)]


def test_fillers_are_recognised_with_punctuation_and_case():
    assert is_filler(w("Um,", 0, 1)) and is_filler(w("uh...", 0, 1)) and is_filler(w("Hmm", 0, 1))
    assert not is_filler(w("like", 0, 1)) and not is_filler(w("umbrella", 0, 1))


def test_find_retakes_drops_the_abandoned_attempt():
    words = [w(t, i * 100, i * 100 + 90) for i, t in enumerate("so the thing is the thing is that it works".split())]
    assert find_retakes(words) == [(1, 4)]


def test_find_retakes_ignores_distant_repeats_and_short_runs():
    words = [w(t, i, i + 1) for i, t in enumerate("a b c d e f g h i j k l m n o a b c".split())]
    assert find_retakes(words, max_lookahead=12) == []
    assert find_retakes([w("go", 0, 1), w("go", 2, 3), w("go", 4, 5)]) == []


def test_find_retakes_matches_near_identical_words_and_keeps_the_last_of_three():
    # Whisper spells a repeated word differently ("recieve"/"receive", "gonna"/"gona"); the last attempt survives.
    text = "okay we gona recieve it okay we gonna receive it okay we gonna receive it today".split()
    words = [w(t, i * 100, i * 100 + 90) for i, t in enumerate(text)]
    assert find_retakes(words) == [(0, 5), (5, 10)]


def test_find_retakes_does_not_merge_different_phrases():
    text = "we sell red shoes and we sell blue shoes too".split()
    words = [w(t, i * 100, i * 100 + 90) for i, t in enumerate(text)]
    assert find_retakes(words) == []


def test_bad_takes_can_be_removed_without_removing_fillers():
    text = "so um the thing is the thing is that it works".split()
    words = [w(t, i * 100, i * 100 + 90) for i, t in enumerate(text)]
    only_takes = CutOptions(remove_silences=False, remove_fillers=False, remove_retakes=True)
    reasons = {r.reason for r in build_edl(words, [], 2000, only_takes).removals}
    assert "retake" in reasons and "filler" not in reasons


SPEECH = [w("Hello", 1000, 1400), w("world.", 1500, 2000), w("Next", 4000, 4300), w("part", 4400, 4800)]


def test_build_edl_trims_lead_tail_and_long_pauses_with_padding():
    edl = build_edl(SPEECH, [(2000, 4000)], 6000, CutOptions(min_silence_ms=400, keep_pad_ms=100))
    assert [(s.src_start_ms, s.src_end_ms) for s in edl.segments] == [(900, 2100), (3900, 4900)]
    assert [s.out_start_ms for s in edl.segments] == [0, 1200]
    assert edl.duration_ms == 2200 and edl.removed_ms == 3800
    assert {r.reason for r in edl.removals} == {"lead", "silence", "tail"}


def test_build_edl_keeps_short_pauses():
    edl = build_edl(SPEECH, [], 4800, CutOptions(min_silence_ms=2500, keep_pad_ms=100))
    # The 2 s gap between "world." and "Next" is under the threshold; only the 1 s lead is not either.
    assert [(s.src_start_ms, s.src_end_ms) for s in edl.segments] == [(0, 4800)]


def test_build_edl_never_cuts_inside_a_kept_word():
    # A detector "silence" that overlaps a quiet word must not eat into it.
    edl = build_edl(SPEECH, [(1300, 1600)], 4800, CutOptions(min_silence_ms=200, keep_pad_ms=0))
    for word in SPEECH:
        assert to_output_ms(edl, word.start_ms) is not None and to_output_ms(edl, word.end_ms - 1) is not None


def test_build_edl_removes_fillers_and_retakes():
    words = [
        w("I", 0, 100),
        w("um", 150, 450),
        w("went", 500, 700),
        w("to", 750, 800),
        w("the", 850, 900),
        w("went", 1000, 1200),
        w("to", 1250, 1300),
        w("the", 1350, 1400),
        w("shop", 1450, 1800),
    ]
    edl = build_edl(words, [], 1800, CutOptions(remove_silences=False))
    reasons = {r.reason for r in edl.removals}
    assert reasons == {"filler", "retake"}
    kept = [x.text for x in remap_words(edl, words)]
    assert kept == ["I", "went", "to", "the", "shop"]


def test_build_edl_options_off_keeps_everything():
    words = [w("um", 0, 300), w("hi", 2000, 2300)]
    off = CutOptions(remove_silences=False, remove_fillers=False, remove_retakes=False)
    edl = build_edl(words, [(300, 2000)], 3000, off)
    assert edl.segments == (Segment(0, 3000, 0),) and edl.removed_ms == 0


def test_build_edl_on_silent_clip_keeps_the_source():
    edl = build_edl([], [(0, 5000)], 5000)
    assert edl.segments == (Segment(0, 5000, 0),)


def test_build_edl_rejects_bad_duration():
    with pytest.raises(ValueError):
        build_edl([], [], 0)


def test_edl_json_round_trip():
    edl = build_edl(SPEECH, [(2000, 4000)], 6000)
    assert Edl.from_json(edl.to_json()) == edl


def test_snap_edl_moves_cuts_onto_frames_and_keeps_order():
    edl = Edl(10_000, (Segment(1010, 2020, 0), Segment(3005, 4990, 1010)), ())
    snapped = snap_edl(edl, 25)  # 40 ms frames
    for s in snapped.segments:
        assert s.src_start_ms % 40 == 0 and s.src_end_ms % 40 == 0
    assert snapped.segments[1].out_start_ms == snapped.segments[0].duration_ms


def test_snap_edl_drops_sub_frame_segments():
    edl = Edl(10_000, (Segment(0, 1000, 0), Segment(1001, 1010, 1000)), ())
    assert len(snap_edl(edl, 30).segments) == 1


def test_remap_words_shifts_into_output_time_and_drops_cut_words():
    edl = Edl(6000, (Segment(1000, 2000, 0), Segment(4000, 5000, 1000)), ())
    out = remap_words(edl, [w("a", 1100, 1300), w("gone", 2500, 2700), w("b", 4100, 4400)])
    assert out == [w("a", 100, 300), w("b", 1100, 1400)]


def test_plan_zooms_alternates_on_cuts_and_adds_spaced_punches():
    edl = Edl(20_000, (Segment(0, 6000, 0), Segment(7000, 20_000, 6000)), ())
    words = [w("this", 2000, 2200), w("NEVER", 3000, 3400), w("costs", 3500, 3900), w("100", 4000, 4300)]
    zooms = plan_zooms(edl, words)
    assert zooms[0].start_ms == 0 and zooms[-1].end_ms == 19_000
    assert any(z.scale == pytest.approx(1.08) for z in zooms)
    punches = [z for z in zooms if z.scale > 1.1]
    assert len(punches) == 1  # NEVER and 100 are within the spacing window; the higher score wins
    for a, b in zip(zooms, zooms[1:], strict=False):
        assert a.end_ms <= b.start_ms


def test_plan_zooms_leaves_the_opening_alone():
    edl = Edl(5000, (Segment(0, 5000, 0),), ())
    assert all(z.scale == 1.0 for z in plan_zooms(edl, [w("100!", 200, 500)]))


def test_zoom_expression():
    assert zoom_expression([]) == "1"
    edl = Edl(20_000, (Segment(0, 6000, 0), Segment(7000, 20_000, 6000)), ())
    expr = zoom_expression(plan_zooms(edl, [w("NEVER", 3000, 3400)]))
    assert expr.startswith("1+") and "between(it," in expr and "min(1,(it-" in expr


def test_limit_edl_caps_the_output_length():
    from video_studio.edit_ops import Edl, Segment, limit_edl

    edl = Edl(10_000, (Segment(0, 3000, 0), Segment(4000, 8000, 3000), Segment(9000, 10_000, 7000)), ())
    capped = limit_edl(edl, 5000)
    assert capped.duration_ms == 5000
    assert capped.segments == (Segment(0, 3000, 0), Segment(4000, 6000, 3000))
    assert any(r.reason == "length" and (r.start_ms, r.end_ms) == (6000, 10_000) for r in capped.removals)
    assert limit_edl(edl, 60_000) == edl


@pytest.mark.parametrize("style", list(ZOOM_STYLES))
def test_every_zoom_style_plans_and_renders_an_expression(style):
    edl = Edl(20_000, (Segment(0, 6000, 0), Segment(7000, 20_000, 6000)), ())
    zooms = plan_zooms(edl, [w("NEVER", 3000, 3400)], style=style)
    punch = [z for z in zooms if z.scale > 1.1]
    assert len(punch) == 1 and punch[0].style == style and punch[0].ease_ms > 0
    expr = zoom_expression(zooms)
    assert expr.startswith("1+") and "between(it," in expr and expr.count("(") == expr.count(")")


def test_zoom_styles_have_distinct_curves_and_unknown_style_is_refused():
    edl = Edl(20_000, (Segment(0, 6000, 0), Segment(7000, 20_000, 6000)), ())
    exprs = {s: zoom_expression(plan_zooms(edl, [w("NEVER", 3000, 3400)], style=s)) for s in ZOOM_STYLES}
    assert len(set(exprs.values())) == len(ZOOM_STYLES)
    with pytest.raises(ValueError, match="unknown zoom style"):
        plan_zooms(edl, [], style="bounce")


def test_caption_options_accept_a_zoom_style_and_refuse_others():
    from pydantic import ValidationError

    from video_studio.caption_pipeline import CaptionOptions

    assert CaptionOptions().zoom_style == "smooth"
    assert CaptionOptions(zoom_style="crash").zoom_style == "crash"
    assert set(CaptionOptions.model_fields["zoom_style"].annotation.__args__) == set(ZOOM_STYLES)
    with pytest.raises(ValidationError):
        CaptionOptions(zoom_style="bounce")


def test_silence_paces_cut_shorter_pauses_as_they_get_faster():
    words = [w("so", 0, 400), w("here", 1000, 1400), w("we", 1700, 2000), w("go", 2150, 2500)]
    silences = [(400, 1000), (1400, 1700), (2000, 2150)]  # 600 ms, 300 ms, 150 ms pauses

    def cuts(pace):
        opts = pace_options(pace)
        edl = build_edl(words, silences, 2500, opts)
        return 2500 - sum(s.src_end_ms - s.src_start_ms for s in edl.segments)

    natural, fast, extra = cuts("natural"), cuts("fast"), cuts("extra_fast")
    assert 0 < natural < fast < extra


def test_pace_options_reject_an_unknown_pace_and_widen_detection():
    assert pace_options("natural").min_silence_ms == 600
    assert pace_options("fast").min_silence_ms == 200
    assert pace_options("extra_fast").min_silence_ms == 100
    assert detect_min_s("extra_fast") == 0.1 and detect_min_s("natural") == 0.2
    with pytest.raises(ValueError):
        pace_options("warp")
