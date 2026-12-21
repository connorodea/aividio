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


def _write_wav(path, samples, rate):
    import wave

    with wave.open(str(path), "wb") as out:
        out.setparams((samples.shape[1] if samples.ndim > 1 else 1, 2, rate, 0, "NONE", "uncompressed"))
        out.writeframes(samples.astype("<i2").tobytes())


@pytest.mark.parametrize(
    ("rate", "channels", "samples"), [(16000, 1, 6500), (44100, 2, 32000), (8000, 1, 513), (48000, 2, 3), (16000, 1, 0)]
)
def test_block_decoder_matches_whole_recording_at_boundaries(tmp_path, monkeypatch, rate, channels, samples):
    import wave

    from video_studio.align import _load_wav_16k

    rng = np.random.default_rng(30)
    wav = tmp_path / "blocks.wav"
    _write_wav(wav, rng.integers(-32767, 32767, size=(samples, channels)).astype("<i2"), rate)
    monkeypatch.setattr(diarize, "BLOCK_FRAMES", 3)
    pcm = _load_wav_16k(wav)
    if len(pcm) < diarize.FRAME:
        pcm = np.pad(pcm, (0, diarize.FRAME - len(pcm)))
    old = np.stack([pcm[i : i + diarize.FRAME] for i in range(0, len(pcm) - diarize.FRAME + 1, diarize.HOP)])
    with wave.open(str(wav), "rb") as reader:
        for start, stop in ((0, len(old)), (2, 13), (4, 10), (len(old), len(old) + 1)):
            blocks = list(diarize._wav_blocks(reader, start, stop))
            assert all(len(b) <= 3 for b in blocks)
            got = np.concatenate(blocks) if blocks else np.empty((0, diarize.FRAME))
            np.testing.assert_array_equal(got, old[start:stop])


def test_spectral_mean_pitch_median_and_labels_across_blocks(monkeypatch):
    pcm, words = scene([("a",) + A, ("b",) + B, ("a",) + A, ("b",) + B])
    frames = diarize._frames(pcm.astype("f8"))
    window, bank = np.hanning(diarize.FRAME), diarize._mel_filters().T
    energy = np.sqrt((frames**2).mean(axis=1))
    threshold = max(energy.max() * 0.1, 1e-4)
    mel = np.log(np.abs(np.fft.rfft(frames * window, n=diarize.N_FFT, axis=1)) ** 2 @ bank + 1e-10)
    pitch = diarize._pitch(frames)
    original_pitch = diarize._pitch

    def bounded_pitch(block):
        assert len(block) <= diarize.BLOCK_FRAMES
        return original_pitch(block)

    monkeypatch.setattr(diarize, "_pitch", bounded_pitch)
    for width in (1, 7, 64):
        monkeypatch.setattr(diarize, "BLOCK_FRAMES", width)
        for a, b in ((1, 35), (17, 100), (93, 313)):
            keep = energy[a:b] > threshold
            spectrum, f0 = diarize._span_print(diarize._blocks(frames, a, b), threshold, window, bank)
            np.testing.assert_allclose(spectrum, mel[a:b][keep].mean(axis=0), atol=2e-12, rtol=1e-12)
            assert f0 == np.log2(np.nanmedian(pitch[a:b][keep]))
        assert diarize.label_speakers(pcm, words) == [0, 1, 0, 1]


def _reference_clusters(centres, weights, max_speakers, threshold):
    active = {
        i: (spectrum, pitch, weight, [i])
        for i, ((spectrum, pitch), weight) in enumerate(zip(centres, weights, strict=True))
    }
    while len(active) > 1:
        distances = []
        for x, (a, pa, _, _) in active.items():
            for y, (b, pb, _, _) in active.items():
                if x < y:
                    distance = diarize.SPECTRUM_WEIGHT * np.sqrt(np.mean((a - b) ** 2))
                    if np.isfinite(pa) and np.isfinite(pb):
                        distance += diarize.PITCH_WEIGHT * abs(pa - pb)
                    distances.append((distance, x, y))
        best, x, y = min(distances)
        if best > threshold and len(active) <= max_speakers:
            break
        a, pa, wa, members = active[x]
        b, pb, wb, joined = active.pop(y)
        pitch = (pa * wa + pb * wb) / (wa + wb) if np.isfinite(pa) and np.isfinite(pb) else np.fmax(pa, pb)
        active[x] = ((a * wa + b * wb) / (wa + wb), pitch, wa + wb, members + joined)
    labels = [0] * len(centres)
    for speaker, (_, _, _, members) in active.items():
        for i in members:
            labels[i] = speaker
    return labels


def test_closest_pair_ties_missing_pitch_and_moved_centres():
    tied = [(np.full(24, n, dtype=float), np.nan) for n in (0, 2, 4, 6, 8)]
    assert diarize._clusters(tied, [1] * 5, 8, 2) == [0, 0, 2, 2, 4]
    for seed in range(8):
        rng = np.random.default_rng(seed)
        centres = [(rng.integers(-2, 3, size=24).astype(float), rng.choice([6.0, 7.0, np.nan])) for _ in range(17)]
        weights = rng.integers(300, 2000, size=len(centres)).tolist()
        expected = _reference_clusters(centres, weights, 4, 1.9)
        assert diarize._clusters(centres, weights.copy(), 4, 1.9) == expected


def test_opt_in_support_requires_pitched_speech_and_repeated_speakers(tmp_path):
    wav = tmp_path / "support.wav"
    for plan, expected_raw, supported in (
        ([("a",) + A], [0], [0]),
        ([("a",) + A, ("b",) + B, ("a",) + A], [0, 1, 0], None),
        ([("a",) + A, ("b",) + B] * 2, [0, 1, 0, 1], [0, 1, 0, 1]),
    ):
        pcm, words = scene(plan)
        _write_wav(wav, pcm * 32767, RATE)
        assert diarize.label_wav(wav, words) == expected_raw
        assert diarize.supported_wav_labels(wav, words) == supported
    words = [SpeakerWord(0, 300), SpeakerWord(1400, 1900)]
    for pcm in (np.zeros(2 * RATE), np.random.default_rng(3).normal(0, 3000, 2 * RATE)):
        _write_wav(wav, pcm, RATE)
        assert diarize.supported_wav_labels(wav, words) is None


def test_clustering_scratch_and_pair_count(monkeypatch):
    n = 128
    centres = [(np.full(diarize.N_MELS, i % 4, dtype=float), np.nan) for i in range(n)]
    original = diarize._distances
    evaluated = 0

    def count_distances(a, pa, b, pb):
        nonlocal evaluated
        distances = original(a, pa, b, pb)
        assert distances.size <= (int(np.ceil(np.sqrt(n)))) ** 2
        evaluated += distances.size
        return distances

    monkeypatch.setattr(diarize, "_distances", count_distances)
    assert diarize._clusters(centres, [1] * n, 1, 0) == [0] * n
    old_evaluations = n * (n - 1) * (n + 1) // 6
    assert evaluated < old_evaluations // 2
