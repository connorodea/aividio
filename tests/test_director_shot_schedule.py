"""Offline regression tests for measured narration shot scheduling."""

from itertools import product

import pytest

from video_studio.director.shot_schedule import weighted_shot_bounds


def test_late_snap_cannot_invert_the_next_cut():
    # First nominal cut 1000 snaps forward to 1300; the next nominal cut is 1100.
    # No remaining word lies near that second cut.
    assert weighted_shot_bounds(0, 3000, [5, 0.5, 9.5], [1300], 400) == [0, 1300, 1301, 3000]


def test_snap_reserves_space_for_remaining_shots():
    assert weighted_shot_bounds(0, 4, [10, 1, 1], [3], 400) == [0, 2, 3, 4]


def test_rounding_cannot_collapse_very_small_weights():
    assert weighted_shot_bounds(100, 110, [0.01, 10, 0.01], [], 400) == [100, 101, 109, 110]


def test_normal_snapping_and_single_shot_are_unchanged():
    assert weighted_shot_bounds(3000, 9000, [1, 1, 1], [5100, 6900], 400) == [3000, 5100, 6900, 9000]
    assert weighted_shot_bounds(3000, 9000, [1], [5100], 400) == [3000, 9000]


@pytest.mark.parametrize("start,end,weights", [(0, 2, [1, 1, 1]), (1, 1, [1]), (-1, 2, [1]), (0, 3, [])])
def test_impossible_interval_is_rejected(start, end, weights):
    with pytest.raises(ValueError, match="cannot fit"):
        weighted_shot_bounds(start, end, weights, [], 400)


@pytest.mark.parametrize("weights", [[0], [-1], [float("nan")], [float("inf")], [1e308, 1e308]])
def test_invalid_weights_are_rejected(weights):
    with pytest.raises(ValueError, match="finite"):
        weighted_shot_bounds(0, 10, weights, [], 400)


def test_dense_and_sparse_word_boundaries_preserve_exact_coverage():
    for span, weights, words in product(
        (3, 4, 10, 100, 1000, 3000),
        product((0.01, 1, 10), repeat=3),
        ([], [1], [2, 2, 3], [0, 1, 2, 3, 9, 99, 999, 2999]),
    ):
        bounds = weighted_shot_bounds(0, span, list(weights), words, 400)
        assert len(bounds) == 4
        assert bounds[0] == 0 and bounds[-1] == span
        assert all(a < b for a, b in zip(bounds, bounds[1:], strict=False))
