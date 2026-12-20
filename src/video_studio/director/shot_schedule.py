"""Bounded weighted shot cuts for measured narration intervals."""

import math


def weighted_shot_bounds(
    start_ms: int, end_ms: int, weights: list[float], word_starts: list[int], snap_ms: int
) -> list[int]:
    """Keep each shot positive and reserve space for every remaining shot.

    Word alignment is preferred, never allowed to consume a later shot's interval.
    Sub-second shots can still be folded by the existing timing stage.
    """
    count = len(weights)
    if not count or start_ms < 0 or end_ms - start_ms < count:
        raise ValueError("Measured narration cannot fit positive shot intervals")
    if any(not math.isfinite(w) or w <= 0 for w in weights):
        raise ValueError("Shot weights must be finite and positive")
    total = sum(weights)
    if not math.isfinite(total):
        raise ValueError("Shot weight sum must be finite")
    bounds = [start_ms]
    acc = 0.0
    for index, weight in enumerate(weights[:-1], start=1):
        acc += weight
        ideal = round(start_ms + (end_ms - start_ms) * (acc / total))
        lo = bounds[-1] + 1
        hi = end_ms - (count - index)
        near = [s for s in word_starts if lo <= s <= hi and abs(s - ideal) <= snap_ms]
        bounds.append(min(near, key=lambda s: abs(s - ideal)) if near else min(max(ideal, lo), hi))
    return [*bounds, end_ms]
