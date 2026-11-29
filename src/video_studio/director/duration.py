"""Bounded director narration planning, independent of providers and billing."""

import math

DEFAULT_MAX_S = 75
MIN_S = 25
BRIEF_MIN_S = 5
SOURCES_RESERVE_MS = 4000


def narration_limits(max_duration_ms: int | None, tail_ms: int, template_cap_s: int | None = None) -> tuple[int, int]:
    """Return inclusive narration limits, or an empty interval if the plan cannot fit a brief.

    The extended template cap is usable only with an explicit total-duration budget.
    Reserve the tail and possible sources card even before the research decision.
    """
    hi = DEFAULT_MAX_S
    if max_duration_ms is not None:
        hi = min(
            template_cap_s if template_cap_s is not None else DEFAULT_MAX_S,
            (max_duration_ms - tail_ms - SOURCES_RESERVE_MS) // 1000,
        )
    return max(BRIEF_MIN_S, min(MIN_S, hi)), hi


def extended_outline_prompt(short_prompt: str, length_s: int) -> str:
    """Keep the short prompt unchanged; expand beat count within the existing schema."""
    if length_s <= DEFAULT_MAX_S:
        return short_prompt
    # The first beat is at most 3.5 s and every other beat at most 15 s.
    minimum = 1 + math.ceil((length_s - 3.5) / 15)
    return (
        short_prompt.replace("vertical short-form explainers", "educational explainers")
        .replace("Use 5-9 beats", f"Use {minimum}-20 beats")
        .replace("4-9 s.", "9-15 s.")
    )
