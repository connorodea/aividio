"""Bounded, complete final-frame coverage for extended director productions."""

from collections.abc import Callable

from video_studio.director.models import FinalReview
from video_studio.providers.base import ProviderError

FRAMES_PER_BATCH = 8
MAX_REVIEW_FRAMES = 180


def review_scene_batches(
    times: list[float], review_batch: Callable[[int, list[float]], FinalReview | None]
) -> FinalReview:
    """Review every rendered clip midpoint, without averaging away a failed segment.

    A missing batch (including a budget refusal) is not a degraded pass. Batch
    indices are local to the request, then converted to global frame indices.
    """
    if not 1 <= len(times) <= MAX_REVIEW_FRAMES:
        raise ProviderError(
            f"Extended final QA needs 1-{MAX_REVIEW_FRAMES} visual frames; found {len(times)}",
            retryable=False,
        )
    frames = []
    totals = []
    problems = []
    for offset in range(0, len(times), FRAMES_PER_BATCH):
        batch = times[offset : offset + FRAMES_PER_BATCH]
        review = review_batch(offset, batch)
        if review is None:
            raise ProviderError(
                f"Extended final QA budget exhausted after {offset}/{len(times)} reviewed frames; "
                "complete visual review is required",
                retryable=False,
            )
        if sorted(frame.index for frame in review.frames) != list(range(len(batch))):
            raise ProviderError("Final QA must score every sampled frame exactly once", retryable=False)
        frames.extend(
            frame.model_copy(update={"index": offset + frame.index})
            for frame in sorted(review.frames, key=lambda item: item.index)
        )
        totals.append(review.total)
        problems.extend(f"Frames {offset}-{offset + len(batch) - 1}: {p}" for p in review.problems)
    return FinalReview(frames=frames, total=min(totals), problems=problems)
