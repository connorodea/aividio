"""Offline tests for director duration arithmetic and extended outline instructions."""

import pytest

from video_studio.director.duration import extended_outline_prompt, narration_limits


@pytest.mark.parametrize(
    ("budget", "tail", "cap", "expected"),
    [
        (None, 500, None, (25, 75)),
        (None, 500, 180, (25, 75)),
        (300_000, 500, None, (25, 75)),
        (300_000, 500, 180, (25, 180)),
        (125_000, 500, 180, (25, 120)),
        (120_000, 1000, 180, (25, 115)),
        (15_000, 500, None, (10, 10)),
        (10_000, 500, None, (5, 5)),
        (9499, 500, None, (5, 4)),
        (0, 500, 180, (5, -5)),
    ],
)
def test_narration_limits_respect_both_ceilings(budget, tail, cap, expected):
    assert narration_limits(budget, tail, cap) == expected


def test_every_feasible_limit_leaves_room_for_tail_and_sources():
    for budget in range(0, 200_000, 113):
        for cap in (None, 120, 180):
            lo, hi = narration_limits(budget, 800, cap)
            if lo <= hi:
                assert hi * 1000 + 800 + 4000 <= budget
                assert hi <= (cap if cap is not None else 75)


SHORT_OUTLINE = (
    "You structure vertical short-form explainers. Use 5-9 beats; ids b1, b2, ... in order. Most beats are 4-9 s."
)


def test_short_prompt_is_byte_identical():
    assert extended_outline_prompt(SHORT_OUTLINE, 75) == SHORT_OUTLINE


@pytest.mark.parametrize(("length", "min_beats"), [(76, 6), (120, 9), (180, 13)])
def test_extended_prompt_has_feasible_beat_count(length, min_beats):
    prompt = extended_outline_prompt(SHORT_OUTLINE, length)
    assert f"Use {min_beats}-20 beats" in prompt
    assert "9-15 s." in prompt
    assert "vertical short-form" not in prompt
    assert 3.5 + (min_beats - 1) * 15 >= length
    assert 3.5 + (min_beats - 2) * 15 < length
