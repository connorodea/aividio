"""Beat detection with numpy + ffmpeg (UPS-680): click-track accuracy, silence, and cut snapping."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np
import pytest

from video_studio.beats import BeatError, beat_times, snap_cuts

SR = 22050


def _write_wav(path: Path, samples: np.ndarray, sr: int = SR) -> Path:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return path


def _click_track(seconds: float, bpm: float, sr: int = SR) -> np.ndarray:
    """A 1 kHz decaying click on every beat over a faint noise floor. Clicks sit at k * 60 / bpm, k >= 1."""
    rng = np.random.default_rng(7)
    out = rng.normal(0.0, 0.005, int(seconds * sr))
    click_len = int(0.02 * sr)
    t = np.arange(click_len) / sr
    click = 0.9 * np.sin(2 * np.pi * 1000 * t) * np.exp(-t / 0.004)
    period = 60.0 / bpm
    k = 1
    while k * period < seconds - 0.05:
        start = int(round(k * period * sr))
        out[start : start + click_len] += click[: len(out) - start]
        k += 1
    return out


def test_click_track_120bpm_beats_land_within_30ms_of_every_half_second(tmp_path):
    wav = _write_wav(tmp_path / "click120.wav", _click_track(10.0, 120.0))

    beats = beat_times(wav)

    expected = [0.5 * k for k in range(1, 20)]  # 0.5 s .. 9.5 s, one per click
    inside = [b for b in beats if 0.25 <= b <= 9.75]
    for want in expected:
        near = [b for b in inside if abs(b - want) <= 0.030]
        assert near, f"no beat within 30 ms of {want:.2f}s; detected {beats}"
    for got in inside:
        assert min(abs(got - e) for e in expected) <= 0.030, f"spurious beat at {got:.3f}s"


def test_silent_file_has_no_beats(tmp_path):
    wav = _write_wav(tmp_path / "silence.wav", np.zeros(3 * SR))

    assert beat_times(wav) == []


def test_beat_times_missing_file_raises(tmp_path):
    with pytest.raises(BeatError):
        beat_times(tmp_path / "does-not-exist.wav")


def test_beat_times_are_sorted_and_within_the_track(tmp_path):
    wav = _write_wav(tmp_path / "click90.wav", _click_track(8.0, 90.0))

    beats = beat_times(wav)

    assert beats == sorted(beats)
    assert beats and 0.0 <= beats[0] and beats[-1] <= 8.0


def test_snap_cuts_moves_each_cut_to_the_nearest_beat_within_shift():
    beats = [1.0, 2.0, 3.0, 4.0]

    assert snap_cuts([1.1, 2.9, 4.2], beats, max_shift=0.25) == [1.0, 3.0, 4.0]


def test_snap_cuts_keeps_a_cut_with_no_beat_within_shift():
    assert snap_cuts([1.5, 3.0], [1.0, 2.0], max_shift=0.25) == [1.5, 3.0]


def test_snap_cuts_never_moves_a_cut_past_its_neighbour():
    # Both cuts want the same beat at 2.0; the earlier cut takes it and the later one stays where it was.
    assert snap_cuts([1.9, 2.1], [2.0], max_shift=0.25) == [2.0, 2.1]


def test_snap_cuts_keeps_order_for_many_cuts():
    cuts = [0.5, 0.9, 1.4, 2.0, 2.6]
    beats = [0.45, 0.95, 1.2, 1.5, 2.05, 2.55]

    out = snap_cuts(cuts, beats, max_shift=0.25)

    assert len(out) == len(cuts)
    assert all(a < b for a, b in zip(out, out[1:], strict=False))
    assert all(abs(o - c) <= 0.25 for o, c in zip(out, cuts, strict=True))


def test_snap_cuts_empty_inputs_are_identity():
    assert snap_cuts([], [1.0, 2.0]) == []
    assert snap_cuts([1.2, 3.3], []) == [1.2, 3.3]


def test_snap_cuts_rejects_unsorted_cuts():
    with pytest.raises(ValueError):
        snap_cuts([2.0, 1.0], [1.0, 2.0])
