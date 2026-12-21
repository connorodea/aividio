"""Feasible narration-to-shot budgets for opt-in extended director jobs."""

import math

SPOKEN_WPS = 2.5
MIN_SHOT_S, MAX_SHOT_S = 1.2, 5.0
MAX_SHOTS = 60
MAX_SCRIPT_LINES = 40


def shot_count_bounds(words: int) -> tuple[int, int]:
    """Inclusive number of shots that can cover a spoken line within the existing shot limits."""
    lo = max(1, math.ceil(words / (SPOKEN_WPS * MAX_SHOT_S)))
    hi = min(MAX_SHOTS, math.floor(words / (SPOKEN_WPS * MIN_SHOT_S)))
    return lo, hi


def shot_budget_problems(word_counts: list[int]) -> list[str]:
    bounds = [shot_count_bounds(n) for n in word_counts]
    problems = [
        f"line {i} has {n} spoken words and cannot fit a {MIN_SHOT_S:g}-{MAX_SHOT_S:g}s shot"
        for i, (n, (lo, hi)) in enumerate(zip(word_counts, bounds, strict=True))
        if lo > hi
    ]
    minimum = sum(lo for lo, _ in bounds)
    if minimum > MAX_SHOTS:
        problems.append(f"script requires at least {minimum} shots; at most {MAX_SHOTS} fit the shot list")
    return problems


def shot_budget_text(word_counts: list[int]) -> str:
    """Tell the writer the exact feasible count interval for each line and the shared schema cap."""
    bounds = [shot_count_bounds(n) for n in word_counts]
    lo = max(3, sum(a for a, _ in bounds))
    hi = min(MAX_SHOTS, sum(b for _, b in bounds))
    rows = ", ".join(f"{i}: {a}-{b}" for i, (a, b) in enumerate(bounds))
    return f"Total shots: {lo}-{hi}; never exceed {MAX_SHOTS}. Required shot counts per line (index: min-max): {rows}."


def extended_script_prompt(prompt: str) -> str:
    return (
        prompt.replace("vertical short-form explainer", "educational explainer")
        + f" Extended narration: use at most {MAX_SCRIPT_LINES} lines; every line must have at least three "
        f"spoken words. Keep the entire script feasible within {MAX_SHOTS} shots, each "
        f"{MIN_SHOT_S:g}-{MAX_SHOT_S:g} seconds. Prefer 6-18 words per line and avoid fragmenting sentences."
    )


def extended_shots_prompt(prompt: str) -> str:
    return (
        prompt.replace("vertical (9:16) short-form explainer", "educational explainer")
        .replace("every 2-4 seconds", "every 3-5 seconds")
        .replace("a 10-word line gets one or two shots", "a 10-word line usually gets one shot")
        + " Follow the supplied per-line and total shot count bounds; allocate weights so every shot lasts "
        f"{MIN_SHOT_S:g}-{MAX_SHOT_S:g} seconds."
    )
