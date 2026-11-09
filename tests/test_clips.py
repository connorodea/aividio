import pytest

from video_studio.clips import Segment, find_clips, parse_srt


def seg(text, start_s, end_s):
    return Segment(start_ms=int(start_s * 1000), end_ms=int(end_s * 1000), text=text)


SRT = """1
00:00:00,000 --> 00:00:05,000
Why do 90% of creators fail?

2
00:00:05,000 --> 00:00:30,000
Because they never stop to plan their content in advance. It is a secret nobody tells you.

3
00:00:30,000 --> 00:00:55,000
And that is exactly why most channels die within a year of starting out.
"""


def test_parse_srt_basic():
    segs = parse_srt(SRT)
    assert segs[0].start_ms == 0 and segs[0].end_ms == 5000
    assert segs[0].text == "Why do 90% of creators fail?"
    assert len(segs) == 3


def test_parse_srt_crlf_bom_no_trailing_blank():
    text = "\ufeff1\r\n00:00:00,000 --> 00:00:02,000\r\nHello world.\r\n"
    segs = parse_srt(text)
    assert len(segs) == 1
    assert segs[0].text == "Hello world."


def test_parse_srt_malformed_timestamp():
    bad = "1\n00:00:00 --> 00:00:02,000\nOops.\n"
    with pytest.raises(ValueError, match="cue 1"):
        parse_srt(bad)


def test_windows_respect_min_max():
    segs = [seg("One.", 0, 3), seg("Two.", 3, 6), seg("Three.", 6, 9)]
    clips = find_clips(segs, min_s=2, max_s=5, count=10)
    assert clips
    for c in clips:
        assert 2000 <= c.end_ms - c.start_ms <= 5000


def test_non_overlapping():
    segs = [seg(f"Sentence number {i} is here.", i * 5, i * 5 + 5) for i in range(10)]
    # 50 s of speech with a 20 s minimum fits at most two non-overlapping clips.
    assert len(find_clips(segs, min_s=20, max_s=60, count=5)) == 2
    long = [seg(f"Sentence number {i} is here.", i * 5, i * 5 + 5) for i in range(40)]
    clips = find_clips(long, min_s=20, max_s=25, count=5)
    assert len(clips) == 5
    for a, b in zip(clips, clips[1:], strict=False):
        assert b.start_ms >= a.end_ms


def test_question_and_full_stop_beats_mid_sentence():
    good = [
        seg("Why do people quit?", 0, 5),
        seg("They never plan ahead. This is the secret to lasting success and growth.", 5, 25),
    ]
    bad = [
        seg("so they just keep going and going without ever stopping", 0, 10),
        seg("to plan ahead or think about what comes next really at all", 10, 22),
    ]
    g = find_clips(good, min_s=20, max_s=60, count=1)[0]
    b = find_clips(bad, min_s=20, max_s=60, count=1)[0]
    assert g.score > b.score
    assert any("question" in r for r in g.reasons)
    assert any("sentence-final" in r for r in g.reasons)
    assert any("mid-sentence" in r for r in b.reasons)


def test_determinism():
    segs = [seg(f"Point number {i} of this talk. ", i * 7, i * 7 + 7) for i in range(12)]
    first = find_clips(segs, min_s=21, max_s=42, count=4)
    second = find_clips(segs, min_s=21, max_s=42, count=4)
    assert first == second
    starts = [c.start_ms for c in first]
    assert starts == sorted(starts)


# --- S11: virality breakdown and a title per clip ---------------------------------------------------------------

VIRAL_KEYS = {"total", "shareability", "hook_strength", "story_quality", "emotional_impact"}


def _pair(first_text, rest_text):
    return [seg(first_text, 0, 8), seg(rest_text, 8, 30)]


def test_clip_has_virality_breakdown_between_0_and_100():
    clip = find_clips(
        _pair("Why do 90% of creators fail?", "They never plan. It is a secret nobody shares."), 15, 60, 1
    )[0]
    scores = clip.virality.as_dict()
    assert set(scores) == VIRAL_KEYS
    assert all(isinstance(v, int) and 0 <= v <= 100 for v in scores.values())


def test_strong_hook_scores_higher_hook_strength_than_flat_opening():
    strong = find_clips(_pair("Why do 90% of creators fail?", "They never plan ahead at all."), 15, 60, 1)[0]
    flat = find_clips(_pair("so then we went to the shop", "and we bought some bread there."), 15, 60, 1)[0]
    assert strong.virality.hook_strength > flat.virality.hook_strength


def test_emotional_words_raise_emotional_impact():
    calm = find_clips(_pair("We moved the files today.", "Then we renamed the folder again."), 15, 60, 1)[0]
    moved = find_clips(
        _pair("I was terrified and heartbroken.", "It was the worst, most painful day, and I love them!"), 15, 60, 1
    )[0]
    assert moved.virality.emotional_impact > calm.virality.emotional_impact


def test_complete_story_beats_cut_off_story_quality():
    done = find_clips(_pair("Here is the plan.", "We tested it. It worked. Done."), 15, 60, 1)[0]
    cut = find_clips(_pair("here is the plan", "we tested it and then it kind of"), 15, 60, 1)[0]
    assert done.virality.story_quality > cut.virality.story_quality


def test_total_is_a_weighted_blend_of_the_four_parts():
    v = find_clips(_pair("Why does this work?", "Because 3 simple steps change everything. Try it!"), 15, 60, 1)[
        0
    ].virality
    parts = [v.shareability, v.hook_strength, v.story_quality, v.emotional_impact]
    assert min(parts) <= v.total <= max(parts)


def test_title_is_first_sentence_trimmed_to_60_chars():
    short = find_clips(_pair("Why do creators fail? They never plan.", "More words follow here."), 15, 60, 1)[0]
    assert short.title == "Why do creators fail?"
    long_first = "word " * 30 + "end."
    t = find_clips(_pair(long_first, "Next."), 15, 60, 1)[0].title
    assert len(t) <= 60 and not t.endswith(" ")


def test_scores_are_deterministic():
    segs = _pair("Why do 90% of creators fail?", "They never plan. It is a secret.")
    assert find_clips(segs, 15, 60, 1) == find_clips(segs, 15, 60, 1)


def test_check_bounds_accepts_15_to_300_and_rejects_the_rest():
    from video_studio.clips import check_bounds

    check_bounds(15, 300)
    for lo, hi in [(14, 60), (15, 301), (60, 30)]:
        with pytest.raises(ValueError):
            check_bounds(lo, hi)
