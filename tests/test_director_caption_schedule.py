"""Regression tests for sparse or rounded ASR caption boundaries."""

from itertools import combinations_with_replacement

import pytest

from video_studio.director.caption_schedule import aligned_caption_intervals


@pytest.mark.parametrize(
    ("starts", "end", "expected"),
    [
        ([0, 500, 1000], 1500, [("a", 0, 500), ("b", 500, 500), ("c", 1000, 500)]),
        ([100, 100, 100], 1000, [("a b c", 100, 900)]),
        ([0, 0, 500], 1000, [("a b", 0, 500), ("c", 500, 500)]),
        ([0, 200, 600], 1000, [("a b", 0, 600), ("c", 600, 400)]),
        ([0, 500, 950], 1000, [("a", 0, 500), ("b c", 500, 500)]),
        ([800, 800, 800], 1000, [("a b c", 800, 200)]),
    ],
)
def test_aligned_caption_intervals(starts, end, expected):
    assert aligned_caption_intervals(["a", "b", "c"], starts, end, 300) == expected


def test_exhaustive_sparse_boundaries_preserve_text_and_never_overlap():
    chunks = ["a", "b", "c", "d", "e"]
    for starts in combinations_with_replacement(range(0, 1000, 100), len(chunks)):
        cues = aligned_caption_intervals(chunks, list(starts), 1000, 300)
        assert " ".join(c[0] for c in cues) == " ".join(chunks)
        assert cues[0][1] == starts[0]
        assert cues[-1][1] + cues[-1][2] == 1000
        assert all(duration > 0 for _, _, duration in cues)
        assert all(a[1] + a[2] == b[1] for a, b in zip(cues, cues[1:], strict=False))
        if len(cues) > 1:
            assert all(duration >= 300 for _, _, duration in cues)


def test_mismatched_input_lengths_fail():
    with pytest.raises(ValueError):
        aligned_caption_intervals(["a", "b"], [0], 1000, 300)
