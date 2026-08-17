import pytest

from autocut.stages.edl import compute_keep_segments

FIXTURE = "tests/fixtures/word_timings.json"


def test_drops_filler_and_merges_gaps():
    keep = compute_keep_segments(
        FIXTURE,
        filler_words=["uh", "um"],
        silence_threshold=0.2,
        max_silence=1.5,
    )
    assert len(keep) == 1
    s, e = keep[0]
    assert s == pytest.approx(0.3)
    assert e == pytest.approx(2.6)


def test_no_filler_no_op():
    keep = compute_keep_segments(
        FIXTURE,
        filler_words=[],
        silence_threshold=0.2,
        max_silence=1.5,
    )
    assert len(keep) == 1


def test_splits_on_long_gap():
    keep = compute_keep_segments(
        FIXTURE,
        filler_words=["uh", "um"],
        silence_threshold=0.2,
        max_silence=0.25,
    )
    # world ends 1.1 (+0.2 pad = 1.3), this starts 1.6 -> gap 0.3 > 0.25 -> split
    assert len(keep) == 2
