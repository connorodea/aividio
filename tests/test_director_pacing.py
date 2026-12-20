"""Provider-free tests of the extended narration-to-shot budget."""

import pytest

from video_studio.director.pacing import (
    MAX_SHOTS,
    extended_script_prompt,
    extended_shots_prompt,
    shot_budget_problems,
    shot_budget_text,
    shot_count_bounds,
)


@pytest.mark.parametrize(
    ("words", "expected"),
    [(0, (1, 0)), (2, (1, 0)), (3, (1, 1)), (12, (1, 4)), (13, (2, 4)), (25, (2, 8)), (26, (3, 8))],
)
def test_exact_shot_count_bounds(words, expected):
    assert shot_count_bounds(words) == expected


def test_count_bounds_match_the_existing_duration_limits():
    for words in range(1, 101):
        feasible = [n for n in range(1, MAX_SHOTS + 1) if 1.2 <= words / 2.5 / n <= 5.0]
        lo, hi = shot_count_bounds(words)
        assert list(range(lo, hi + 1)) == feasible


def test_three_minute_script_has_a_feasible_shot_budget():
    counts = [15] * 30  # 450 spoken words at 150 words/minute
    assert shot_budget_problems(counts) == []
    assert "Total shots: 60-60" in shot_budget_text(counts)
    assert "29: 2-5" in shot_budget_text(counts)


def test_infeasible_script_reports_the_schema_cap_before_shot_generation():
    assert shot_budget_problems([13] * 31) == ["script requires at least 62 shots; at most 60 fit the shot list"]


def test_very_short_spoken_line_is_rejected():
    assert shot_budget_problems([12, 2, 12]) == ["line 1 has 2 spoken words and cannot fit a 1.2-5s shot"]


def test_extended_prompts_keep_existing_schema_and_timing_limits():
    script = extended_script_prompt("You write narration for a vertical short-form explainer.")
    shots = extended_shots_prompt(
        "You plan a vertical (9:16) short-form explainer every 2-4 seconds; a 10-word line gets one or two shots."
    )
    assert "vertical" not in script and "at most 40 lines" in script and "60 shots" in script
    assert "vertical" not in shots and "every 3-5 seconds" in shots
    assert "per-line and total shot count bounds" in shots
