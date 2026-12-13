"""Tests for the reworked `beat-analyze` analysis tool (`video_studio.tools.beats`)."""

from __future__ import annotations

import importlib.util
import json
import math
import shutil
import sys
import types
import wave
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest

from video_studio.tools import TOOLS, get_tool
from video_studio.tools.base import Tool, ToolInputError
from video_studio.tools.beats import BeatAnalyzeTool, analyze_audio, compute_beat_cuts

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _write_click_track(path: Path, duration_s: float = 4.0, bpm: float = 120.0, sr: int = 22050) -> Path:
    """Synthesize a crisp percussive click track WAV at exact `bpm`."""
    n_samples = int(round(duration_s * sr))
    audio = np.zeros(n_samples, dtype=np.float32)
    period_s = 60.0 / bpm
    click_len = int(0.03 * sr)
    t_click = np.arange(click_len, dtype=np.float32) / sr
    click = (0.7 * np.sin(2.0 * math.pi * 1000.0 * t_click) + 0.3 * np.sin(2.0 * math.pi * 2500.0 * t_click)) * np.exp(
        -t_click * 140.0
    )
    beat_idx = 0
    while True:
        t0 = beat_idx * period_s
        start = int(round(t0 * sr))
        if start >= n_samples:
            break
        end = min(n_samples, start + click_len)
        gain = 0.95 if beat_idx % 4 == 0 else 0.72
        audio[start:end] += gain * click[: end - start]
        beat_idx += 1

    pcm16 = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    return path


def _fake_librosa_module() -> types.ModuleType:
    """Lightweight deterministic stub of librosa APIs used by `analyze_audio` for offline tests."""
    lib = types.ModuleType("librosa")

    def load(path: str, sr: int = 22050, mono: bool = True) -> tuple[np.ndarray, int]:
        del mono
        with wave.open(path, "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            rate = wf.getframerate()
        y = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        return y, sr or rate

    def get_duration(*, y: np.ndarray, sr: int) -> float:
        return float(len(y)) / float(sr) if sr else 0.0

    def frames_to_time(frames: Any, *, sr: int, hop_length: int = 512) -> np.ndarray:
        return np.asarray(frames, dtype=np.float64) * (float(hop_length) / float(sr))

    onset_mod = types.SimpleNamespace()

    def onset_strength(*, y: np.ndarray, sr: int, hop_length: int = 512) -> np.ndarray:
        del sr
        n_frames = max(1, len(y) // hop_length)
        env = np.array(
            [float(np.sqrt(np.mean(y[i * hop_length : (i + 1) * hop_length] ** 2))) for i in range(n_frames)],
            dtype=np.float64,
        )
        return env

    onset_mod.onset_strength = onset_strength

    beat_mod = types.SimpleNamespace()

    def beat_track(*, onset_envelope: np.ndarray, sr: int, hop_length: int = 512) -> tuple[np.ndarray, np.ndarray]:
        duration_s = len(onset_envelope) * hop_length / float(sr)
        beat_times = np.arange(0.5, duration_s, 0.5)
        beat_frames = np.round(beat_times * sr / hop_length).astype(int)
        beat_frames = beat_frames[beat_frames < len(onset_envelope)]
        return np.array([120.0]), beat_frames

    beat_mod.beat_track = beat_track

    feature_mod = types.SimpleNamespace()

    def rms(*, y: np.ndarray, hop_length: int = 512) -> np.ndarray:
        n_frames = max(1, len(y) // hop_length)
        vals = np.array(
            [float(np.sqrt(np.mean(y[i * hop_length : (i + 1) * hop_length] ** 2))) for i in range(n_frames)],
            dtype=np.float64,
        )
        return vals[np.newaxis, :]

    def mfcc(*, y: np.ndarray, sr: int, n_mfcc: int = 12, hop_length: int = 512) -> np.ndarray:
        del sr
        n_frames = max(1, len(y) // hop_length)
        return np.ones((n_mfcc, n_frames), dtype=np.float64)

    feature_mod.rms = rms
    feature_mod.mfcc = mfcc

    segment_mod = types.SimpleNamespace()

    def agglomerative(data: np.ndarray, k: int) -> np.ndarray:
        n_frames = data.shape[1]
        return np.linspace(0, n_frames - 1, k + 1, dtype=int)[:-1]

    segment_mod.agglomerative = agglomerative

    lib.load = load  # type: ignore[attr-defined]
    lib.get_duration = get_duration  # type: ignore[attr-defined]
    lib.frames_to_time = frames_to_time  # type: ignore[attr-defined]
    lib.onset = onset_mod  # type: ignore[attr-defined]
    lib.beat = beat_mod  # type: ignore[attr-defined]
    lib.feature = feature_mod  # type: ignore[attr-defined]
    lib.segment = segment_mod  # type: ignore[attr-defined]
    return lib


def test_beat_analyze_registered_and_no_motion_engine_registry() -> None:
    assert "beat-analyze" in TOOLS
    tool = get_tool("beat-analyze")
    assert isinstance(tool, Tool)
    assert tool.name == "beat-analyze"
    assert tool.category == "audio"
    assert "ISC" in tool.license
    jsonschema.Draft7Validator.check_schema(tool.params_schema)
    # Confirm duplicate motion engine registry is gone.
    assert importlib.util.find_spec("video_studio.motion") is None


def test_beat_analyze_available_reports_missing_librosa(monkeypatch: pytest.MonkeyPatch) -> None:
    real_find = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a, **k: None if name == "librosa" else real_find(name, *a, **k)
    )
    ok, reason = BeatAnalyzeTool().available()
    assert ok is False
    assert "librosa" in reason
    assert "beats" in reason


def test_compute_beat_cuts_spacing_and_options() -> None:
    cuts = compute_beat_cuts([0.5, 1.0, 1.5, 2.0, 2.5], duration_s=3.0, cut_every_n_beats=2, start_beat=1, fps=30.0)
    # Selected beats: 1.0 (frame 30), 2.0 (frame 60) -> (0, 30), (30, 60), (60, 90)
    assert cuts == [(0, 30), (30, 60), (60, 90)]

    empty = compute_beat_cuts([], duration_s=2.0, fps=30.0)
    assert empty == [(0, 60)]


def test_beat_analyze_validation_errors(tmp_path: Path) -> None:
    tool = BeatAnalyzeTool()
    wav = _write_click_track(tmp_path / "click.wav", duration_s=1.0)
    tool.validate({"audio": wav}, {"fps": 30, "cut_every_n_beats": 2})

    with pytest.raises(ToolInputError):
        tool.validate({}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"audio": tmp_path / "missing.wav"}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"audio": wav}, {"unknown_param": 1})
    with pytest.raises(ToolInputError):
        tool.validate({"audio": wav}, {"cut_every_n_beats": 0})
    with pytest.raises(ToolInputError):
        tool.validate({"audio": wav}, {"fps": True})


def test_beat_analyze_run_produces_report_and_cuts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wav = _write_click_track(tmp_path / "click_120bpm.wav", duration_s=4.0, bpm=120.0)
    if importlib.util.find_spec("librosa") is None:
        fake_lib = _fake_librosa_module()
        monkeypatch.setitem(sys.modules, "librosa", fake_lib)
        real_find = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name, *a, **k: object() if name == "librosa" else real_find(name, *a, **k),
        )

    tool = BeatAnalyzeTool()
    ok, reason = tool.available()
    assert ok is True and reason == ""

    res = tool.run({"audio": wav}, {"fps": 30.0, "cut_every_n_beats": 2}, tmp_path / "out")
    assert len(res.files) == 1
    report_path = res.files[0]
    assert report_path.name == "beats.json" and report_path.is_file()

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["tool"] == "beat-analyze"
    assert report["tempo_bpm"] == pytest.approx(120.0, abs=10.0)
    assert report["beat_count"] >= 4
    assert report["duration_s"] == pytest.approx(4.0, abs=0.1)
    assert len(report["sections"]) >= 1
    assert len(report["beat_cuts"]) >= 2
    assert report["beat_cuts"][0]["start_frame"] == 0
    assert report["beat_cuts"][-1]["end_frame"] == round(report["duration_s"] * 30.0)

    # Also test direct analyze_audio helper
    direct = analyze_audio(wav)
    assert direct["beat_count"] == report["beat_count"]
