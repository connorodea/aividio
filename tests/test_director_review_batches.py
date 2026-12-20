"""Extended final visual review: complete coverage, bounded batches and budget refusals."""

import pytest

from video_studio.director.models import FinalReview
from video_studio.director.review_batches import MAX_REVIEW_FRAMES, review_scene_batches
from video_studio.providers.base import ProviderError


def reply(count, score=8):
    return FinalReview.model_validate(
        {
            "frames": [
                {"index": i, "visual": 8, "caption_legible": True, "matches_narration": 8}
                for i in reversed(range(count))
            ],
            "total": score,
            "problems": ["fixture note"],
        }
    )


@pytest.mark.parametrize("count", [1, 8, 9, 15, 60, MAX_REVIEW_FRAMES])
def test_complete_bounded_coverage(count):
    times = [i + 0.5 for i in range(count)]
    seen = []

    def review(offset, batch):
        assert offset == len(seen)
        assert 1 <= len(batch) <= 8
        seen.extend(batch)
        return reply(len(batch))

    result = review_scene_batches(times, review)
    assert seen == times
    assert [f.index for f in result.frames] == list(range(count))
    assert result.total == 8
    assert result.problems[-1].endswith("fixture note")


def test_weak_batch_and_unrelated_frame_cannot_be_averaged_away():
    def review(offset, batch):
        result = reply(len(batch), score=3 if offset else 9)
        if offset:
            result.frames[0].matches_narration = 1
            result.frames[0].caption_legible = False
        return result

    result = review_scene_batches(list(range(9)), review)
    assert result.total == 3
    assert result.frames[8].matches_narration == 1
    assert result.frames[8].caption_legible is False
    assert result.problems == ["Frames 0-7: fixture note", "Frames 8-8: fixture note"]


@pytest.mark.parametrize("stop", [0, 8, 16])
def test_budget_exhaustion_never_returns_partial_approval(stop):
    calls = []

    def review(offset, batch):
        calls.append(offset)
        return None if offset == stop else reply(len(batch))

    with pytest.raises(ProviderError, match=f"budget exhausted after {stop}/17") as exc:
        review_scene_batches(list(range(17)), review)
    assert not exc.value.retryable
    assert calls == list(range(0, stop + 1, 8))


@pytest.mark.parametrize("indices", [[], [0, 0], [0, 2], [-1, 1], [0, 1, 2]])
def test_invalid_later_batch_is_rejected(indices):
    def review(offset, batch):
        if not offset:
            return reply(len(batch))
        result = reply(len(indices))
        for frame, index in zip(result.frames, indices, strict=True):
            frame.index = index
        return result

    with pytest.raises(ProviderError, match="every sampled frame exactly once"):
        review_scene_batches(list(range(10)), review)


@pytest.mark.parametrize("count", [0, MAX_REVIEW_FRAMES + 1])
def test_invalid_count_never_calls_provider(count):
    def unexpected(*args):
        pytest.fail("invalid frame count reached provider")

    with pytest.raises(ProviderError, match="visual frames"):
        review_scene_batches(list(range(count)), unexpected)
