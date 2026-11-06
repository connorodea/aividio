"""Speaker labels from audio (src/video_studio/diarize.py), on synthetic voices."""

import numpy as np
import pytest

from video_studio import diarize
from video_studio.diarize import SpeakerWord

RATE = diarize.SAMPLE_RATE


def voice(f0: float, formant: float, seconds: float, seed: int) -> np.ndarray:
    """A harmonic tone at f0 whose harmonics peak near `formant`, with a little pitch wobble and noise."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * RATE)) / RATE
    wobble = 1 + 0.03 * np.sin(2 * np.pi * rng.uniform(2, 5) * t)
    phase = 2 * np.pi * np.cumsum(f0 * wobble) / RATE
    out = np.zeros_like(t)
    for k in range(1, int(4000 / f0)):
        out += np.exp(-((((k * f0) - formant) / 900.0) ** 2)) * np.sin(k * phase)
    out += 0.02 * rng.standard_normal(t.size)
    return (0.3 * out / np.abs(out).max()).astype(np.float32)


def scene(plan):
    """plan: [(speaker, f0, formant)] one 0.8 s word each, 0.7 s apart."""
    pcm = np.zeros(int(len(plan) * 1.5 * RATE) + RATE, dtype=np.float32)
    words = []
    for i, (_who, f0, formant) in enumerate(plan):
        start = int((0.2 + i * 1.5) * RATE)
        clip = voice(f0, formant, 0.8, seed=i)
        pcm[start : start + clip.size] += clip
        words.append(SpeakerWord(int(start / RATE * 1000), int((start + clip.size) / RATE * 1000)))
    return pcm, words


A, B = (110, 600), (210, 1800)


def test_two_voices_get_two_labels_numbered_by_first_appearance():
    plan = [("a",) + A, ("a",) + A, ("b",) + B, ("a",) + A, ("b",) + B, ("b",) + B]
    pcm, words = scene(plan)
    assert diarize.label_speakers(pcm, words) == [0, 0, 1, 0, 1, 1]


def test_one_voice_gets_one_label():
    pcm, words = scene([("a",) + A] * 5)
    assert diarize.label_speakers(pcm, words) == [0] * 5


def test_voice_order_does_not_change_the_numbering_rule():
    pcm, words = scene([("b",) + B, ("a",) + A, ("b",) + B])
    assert diarize.label_speakers(pcm, words) == [0, 1, 0]


def test_max_speakers_forces_merging():
    pcm, words = scene([("a",) + A, ("b",) + B, ("c", 150, 1200), ("a",) + A])
    assert max(diarize.label_speakers(pcm, words, max_speakers=2)) == 1


def test_no_words_and_silence():
    assert diarize.label_speakers(np.zeros(RATE, dtype=np.float32), []) == []
    words = [SpeakerWord(0, 500), SpeakerWord(1500, 2000)]
    assert diarize.label_speakers(np.zeros(3 * RATE, dtype=np.float32), words) == [0, 0]


def test_group_spans_joins_short_runs_to_a_neighbour():
    words = [SpeakerWord(0, 100), SpeakerWord(2000, 3000), SpeakerWord(5000, 5100), SpeakerWord(7000, 8000)]
    # the short leading run joins the next span, the short run after the long one joins the span before it
    assert diarize.group_spans(words) == [[0, 1, 2], [3]]


@pytest.mark.parametrize("n", [1, 2])
def test_words_closer_than_the_gap_stay_in_one_span(n):
    words = [SpeakerWord(i * 600, i * 600 + 500) for i in range(n + 2)]
    assert diarize.group_spans(words) == [list(range(n + 2))]
