"""Unit tests for offline, deterministic procedural SFX synthesis."""

import hashlib
import wave

import numpy as np
import pytest

from video_studio import film_sfx


@pytest.mark.parametrize("cue", film_sfx.SFX_NAMES)
def test_each_cue_is_deterministic_non_silent_and_valid_wav(cue, tmp_path):
    a = film_sfx.synthesize_sfx(cue)
    b = film_sfx.synthesize_sfx(cue)
    assert np.array_equal(a, b), f"{cue} synthesis must be deterministic"
    assert a.ndim == 1 and len(a) > 500
    assert float(np.max(np.abs(a))) > 0.25
    assert float(np.max(np.abs(a))) <= 1.0

    wav_a = film_sfx.render_sfx_wav(cue, tmp_path / f"{cue}_a.wav")
    wav_b = film_sfx.render_sfx_wav(cue, tmp_path / f"{cue}_b.wav")
    assert hashlib.sha256(wav_a.read_bytes()).hexdigest() == hashlib.sha256(wav_b.read_bytes()).hexdigest()

    with wave.open(str(wav_a), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == film_sfx.SAMPLE_RATE
        assert wf.getnframes() == len(a)


def test_aliases_and_unknown_cue():
    assert film_sfx.normalize_sfx_name("ui click") == "ui_click"
    assert film_sfx.normalize_sfx_name("UI-Click") == "ui_click"
    assert film_sfx.normalize_sfx_name("impact") == "hit"
    with pytest.raises(ValueError, match="unknown sfx"):
        film_sfx.normalize_sfx_name("airhorn")


def test_build_film_soundtrack_mixes_scenes_deterministically(tmp_path):
    scenes = [
        {"duration_s": 2.0, "kind": "calm", "sfx": ["whoosh"], "hud_pop": "+1"},
        {"duration_s": 1.5, "kind": "montage", "impact_flash": True, "sfx": ["ui_click"]},
        {"duration_s": 2.5, "kind": "title_card", "narrator_text": "FOCUS", "sfx": ["riser"]},
    ]
    out1 = tmp_path / "mix1.wav"
    out2 = tmp_path / "mix2.wav"
    info1 = film_sfx.build_film_soundtrack(scenes, out1)
    info2 = film_sfx.build_film_soundtrack(scenes, out2)

    assert info1["duration_s"] == pytest.approx(6.0, abs=0.05)
    assert info1["provenance"]["youtube_safe"] is True
    assert info1["provenance"]["offline"] is True
    assert info1["provenance"]["deterministic"] is True
    assert {"whoosh", "pop", "hit", "ui_click", "typewriter", "riser"}.issubset(set(info1["cues_used"]))
    assert out1.read_bytes() == out2.read_bytes()
    assert info1["event_count"] == info2["event_count"]
