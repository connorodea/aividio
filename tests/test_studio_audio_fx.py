"""Audio clean-up and phrase splicing, measured on real ffmpeg output (no mocks, no database)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from video_studio.studio import audio_fx as fx

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)

RATE = 48000


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-y", *args], check=True, capture_output=True, timeout=120)


def _probe(path: Path) -> list[dict]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    return json.loads(out)["streams"]


def _pcm(path: Path) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"],
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout
    return np.frombuffer(raw, dtype=np.float32)


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x.astype(np.float64)))))


def _span(x: np.ndarray, a_s: float, b_s: float) -> np.ndarray:
    return x[int(a_s * RATE) : int(b_s * RATE)]


def _db(ratio: float) -> float:
    return 20 * float(np.log10(ratio))


def _make_noisy_tone(path: Path, tone_db: float = -14.0) -> Path:
    """3 s: a 220 Hz tone with white noise at -20 dB; the tone is muted from 1 s to 2 s (noise-only gap)."""
    _ff(
        "-f", "lavfi", "-i", f"sine=f=220:d=3:r={RATE}",
        "-f", "lavfi", "-i", f"anoisesrc=d=3:c=white:a=0.1:r={RATE}:seed=7",
        "-filter_complex",
        f"[0:a]volume={tone_db + 18}dB,volume=0:enable='between(t,1,2)'[t];"
        "[t][1:a]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo[o]",
        "-map", "[o]", "-c:a", "pcm_s16le", str(path),
    )  # fmt: skip
    return path


def _make_tone(path: Path, freq: int, seconds: float, amp: float, *, rate: int = RATE, layout: str = "stereo") -> Path:
    _ff(
        "-f", "lavfi", "-i", f"sine=f={freq}:d={seconds}:r={rate}",
        "-af", f"volume={amp * 8},aformat=channel_layouts={layout}",
        "-c:a", "pcm_s16le", str(path),
    )  # fmt: skip
    return path


@pytest.fixture
def noisy(tmp_path: Path) -> Path:
    return _make_noisy_tone(tmp_path / "noisy.wav")


@pytest.fixture
def loud(tmp_path: Path) -> Path:
    return _make_noisy_tone(tmp_path / "loud.wav", tone_db=-3.0)


@pytest.fixture
def tone3(tmp_path: Path) -> Path:
    return _make_tone(tmp_path / "tone3.wav", 220, 3.0, 0.3)


def _noise_to_tone_db(path: Path) -> float:
    pcm = _pcm(path)
    return _db(_rms(_span(pcm, 1.2, 1.8)) / _rms(_span(pcm, 0.2, 0.8)))


def test_duration_ms(tone3: Path) -> None:
    assert abs(fx.duration_ms(tone3) - 3000) <= 2


def test_measure_loudness_orders_clips(noisy: Path, loud: Path) -> None:
    quiet, hot = fx.measure_loudness(noisy), fx.measure_loudness(loud)
    assert isinstance(quiet, fx.Loudness)
    assert hot.integrated_lufs > quiet.integrated_lufs + 8
    assert quiet.true_peak_db < 0


@pytest.mark.parametrize("fixture_name", ["noisy", "loud"])
def test_cleanup_hits_loudness_target(request: pytest.FixtureRequest, tmp_path: Path, fixture_name: str) -> None:
    src = request.getfixturevalue(fixture_name)
    dst = tmp_path / "out.wav"
    report = fx.cleanup_audio(src, dst)
    measured = fx.measure_loudness(dst)
    assert abs(measured.integrated_lufs - (-16.0)) <= 1.0
    assert measured.true_peak_db < -1.0
    assert report.after == measured
    assert report.before.integrated_lufs != pytest.approx(-16.0, abs=0.5)
    assert report.filters[0] == "highpass=f=80" and report.filters[-1] == "loudnorm"
    assert abs(fx.duration_ms(dst) - fx.duration_ms(src)) <= 30


def test_cleanup_custom_target(noisy: Path, tmp_path: Path) -> None:
    dst = tmp_path / "out.wav"
    fx.cleanup_audio(noisy, dst, target_lufs=-23.0, true_peak_db=-2.0)
    measured = fx.measure_loudness(dst)
    assert abs(measured.integrated_lufs - (-23.0)) <= 1.0
    assert measured.true_peak_db < -1.5


def test_denoise_lowers_noise_floor(noisy: Path, tmp_path: Path) -> None:
    on, off = tmp_path / "on.wav", tmp_path / "off.wav"
    fx.cleanup_audio(noisy, on, denoise=True)
    fx.cleanup_audio(noisy, off, denoise=False)
    before, with_dn, without_dn = _noise_to_tone_db(noisy), _noise_to_tone_db(on), _noise_to_tone_db(off)
    assert with_dn < without_dn - 3.0
    assert with_dn < before - 3.0


def test_filter_flags_change_chain(noisy: Path, tmp_path: Path) -> None:
    full = fx.cleanup_audio(noisy, tmp_path / "a.wav")
    bare = fx.cleanup_audio(noisy, tmp_path / "b.wav", denoise=False, eq=False)
    assert any(f.startswith("afftdn") for f in full.filters)
    assert sum(f.startswith("equalizer") for f in full.filters) == 2
    assert bare.filters == ["highpass=f=80", "loudnorm"]


@pytest.mark.parametrize(("suffix", "codec"), [(".m4a", "aac"), (".mp3", "mp3"), (".wav", "pcm_s16le")])
def test_cleanup_output_formats(noisy: Path, tmp_path: Path, suffix: str, codec: str) -> None:
    dst = tmp_path / f"out{suffix}"
    fx.cleanup_audio(noisy, dst)
    assert _probe(dst)[0]["codec_name"] == codec
    assert abs(fx.duration_ms(dst) - 3000) <= 60


def test_cleanup_accepts_mp3_input(noisy: Path, tmp_path: Path) -> None:
    mp3 = tmp_path / "in.mp3"
    _ff("-i", str(noisy), "-c:a", "libmp3lame", "-b:a", "192k", str(mp3))
    dst = tmp_path / "out.wav"
    fx.cleanup_audio(mp3, dst)
    assert abs(fx.measure_loudness(dst).integrated_lufs - (-16.0)) <= 1.0


def test_cleanup_video_keeps_video_stream(noisy: Path, tmp_path: Path) -> None:
    video = tmp_path / "in.mp4"
    _ff(
        "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=3", "-i", str(noisy),
        "-c:v", "mpeg4", "-c:a", "pcm_s16le", "-shortest", str(video.with_suffix(".mov")),
    )  # fmt: skip
    src = video.with_suffix(".mov")
    dst = tmp_path / "out.mp4"
    fx.cleanup_audio(src, dst)
    v_in = next(s for s in _probe(src) if s["codec_type"] == "video")
    streams = _probe(dst)
    v_out = next(s for s in streams if s["codec_type"] == "video")
    a_out = next(s for s in streams if s["codec_type"] == "audio")
    assert v_out["codec_name"] == v_in["codec_name"] == "mpeg4"
    assert (v_out["width"], v_out["height"]) == (320, 240)
    assert a_out["codec_name"] == "aac"
    assert abs(fx.measure_loudness(dst).integrated_lufs - (-16.0)) <= 1.0


def test_cleanup_errors(noisy: Path, tmp_path: Path) -> None:
    with pytest.raises(fx.AudioFxError, match="not found"):
        fx.cleanup_audio(tmp_path / "missing.wav", tmp_path / "o.wav")
    with pytest.raises(fx.AudioFxError, match="unsupported output"):
        fx.cleanup_audio(noisy, tmp_path / "o.xyz")
    with pytest.raises(fx.AudioFxError, match="target_lufs"):
        fx.cleanup_audio(noisy, tmp_path / "o.wav", target_lufs=3)
    silent = tmp_path / "silent.wav"
    _ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "2", str(silent))
    with pytest.raises(fx.AudioFxError, match="silent"):
        fx.cleanup_audio(silent, tmp_path / "o.wav")


def test_measure_and_duration_errors(tmp_path: Path) -> None:
    with pytest.raises(fx.AudioFxError, match="not found"):
        fx.measure_loudness(tmp_path / "nope.wav")
    with pytest.raises(fx.AudioFxError, match="not found"):
        fx.duration_ms(tmp_path / "nope.wav")
    video_only = tmp_path / "v.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=s=160x120:r=10:d=1", "-c:v", "mpeg4", str(video_only))
    with pytest.raises(fx.AudioFxError, match="no audio stream"):
        fx.measure_loudness(video_only)


def test_missing_binary_is_audiofxerror(monkeypatch: pytest.MonkeyPatch, tone3: Path) -> None:
    monkeypatch.setattr(fx, "FFPROBE", "ffprobe-does-not-exist")
    with pytest.raises(fx.AudioFxError, match="not installed"):
        fx.duration_ms(tone3)


def _splice(tone3: Path, tmp_path: Path, **kw) -> tuple[Path, fx.SpliceReport]:
    rep = _make_tone(tmp_path / "rep.wav", 330, 1.0, 0.3)
    dst = tmp_path / "spliced.wav"
    args = {"start_ms": 1003, "end_ms": 1803, "replacement": rep, **kw}
    return dst, fx.splice_phrase(tone3, dst, **args)


def test_splice_duration(tone3: Path, tmp_path: Path) -> None:
    dst, report = _splice(tone3, tmp_path)
    expected = 1003 + report.replacement_ms + (3000 - 1803)
    assert abs(report.replacement_ms - 1000) <= 30
    assert report.delta_ms == report.replacement_ms - 800
    assert abs(report.new_duration_ms - expected) <= 30
    assert abs(fx.duration_ms(dst) - expected) <= 30


def test_splice_has_no_click_at_joins(tone3: Path, tmp_path: Path) -> None:
    dst, report = _splice(tone3, tmp_path)
    pcm = _pcm(dst)
    # A 330 Hz sine of amplitude 0.3 steps at most 0.3*2*pi*330/48000 = 0.013 per sample; two summed uncorrelated
    # tones in the equal-power overlap can reach about 0.02. A hard cut here jumps ~0.3, so 0.04 separates them.
    limit = 0.04
    for join_ms in (1003, 1003 + report.replacement_ms):
        window = pcm[int((join_ms - 20) * RATE / 1000) : int((join_ms + 20) * RATE / 1000)]
        assert float(np.max(np.abs(np.diff(window)))) < limit
    assert float(np.max(np.abs(np.diff(pcm)))) < limit


def test_splice_without_crossfade_does_click(tone3: Path, tmp_path: Path) -> None:
    dst, _ = _splice(tone3, tmp_path, crossfade_ms=0)
    assert float(np.max(np.abs(np.diff(_pcm(dst))))) > 0.1


def test_splice_edges_of_file(tone3: Path, tmp_path: Path) -> None:
    rep = _make_tone(tmp_path / "rep.wav", 330, 0.5, 0.3)
    head = tmp_path / "head.wav"
    r1 = fx.splice_phrase(tone3, head, start_ms=0, end_ms=1000, replacement=rep)
    assert abs(r1.new_duration_ms - (r1.replacement_ms + 2000)) <= 30
    tail = tmp_path / "tail.wav"
    r2 = fx.splice_phrase(tone3, tail, start_ms=2000, end_ms=3000, replacement=rep)
    assert abs(r2.new_duration_ms - (2000 + r2.replacement_ms)) <= 30
    whole = tmp_path / "whole.wav"
    r3 = fx.splice_phrase(tone3, whole, start_ms=0, end_ms=3000, replacement=rep)
    assert abs(r3.new_duration_ms - r3.replacement_ms) <= 30


def test_splice_converts_rate_and_channels(tone3: Path, tmp_path: Path) -> None:
    rep = _make_tone(tmp_path / "rep22.wav", 330, 0.6, 0.3, rate=22050, layout="mono")
    dst = tmp_path / "out.wav"
    report = fx.splice_phrase(tone3, dst, start_ms=500, end_ms=900, replacement=rep)
    stream = _probe(dst)[0]
    assert (stream["sample_rate"], stream["channels"]) == ("48000", 2)
    assert abs(report.new_duration_ms - (500 + report.replacement_ms + 2100)) <= 30


def test_splice_trims_replacement_silence(tone3: Path, tmp_path: Path) -> None:
    padded = tmp_path / "padded.wav"
    _ff(
        "-f", "lavfi", "-i", f"sine=f=330:d=0.5:r={RATE}",
        "-af", "volume=2.4,adelay=400|400,apad=pad_dur=0.4,aformat=channel_layouts=stereo",
        "-c:a", "pcm_s16le", str(padded),
    )  # fmt: skip
    assert fx.duration_ms(padded) > 1250
    r = fx.splice_phrase(tone3, tmp_path / "o2.wav", start_ms=1000, end_ms=1500, replacement=padded)
    assert abs(r.replacement_ms - 500) <= 40


def test_splice_matches_loudness(tmp_path: Path) -> None:
    src = _make_tone(tmp_path / "quiet.wav", 220, 4.0, 0.05)
    rep = _make_tone(tmp_path / "hot.wav", 330, 0.8, 0.35)
    on, off = tmp_path / "on.wav", tmp_path / "off.wav"
    r = fx.splice_phrase(src, on, start_ms=1500, end_ms=2300, replacement=rep, match_loudness=True)
    fx.splice_phrase(src, off, start_ms=1500, end_ms=2300, replacement=rep, match_loudness=False)
    mid = (1.5 + 0.1, 1.5 + r.replacement_ms / 1000 - 0.1)
    around = _rms(_span(_pcm(on), 0.2, 1.2))
    matched = _db(_rms(_span(_pcm(on), *mid)) / around)
    unmatched = _db(_rms(_span(_pcm(off), *mid)) / around)
    assert abs(matched) < 1.5
    assert unmatched > 12


def test_splice_to_compressed_output(tone3: Path, tmp_path: Path) -> None:
    rep = _make_tone(tmp_path / "rep.wav", 330, 0.5, 0.3)
    dst = tmp_path / "out.m4a"
    report = fx.splice_phrase(tone3, dst, start_ms=1000, end_ms=1500, replacement=rep)
    assert _probe(dst)[0]["codec_name"] == "aac"
    assert abs(fx.duration_ms(dst) - report.new_duration_ms) <= 5


def test_splice_errors(tone3: Path, tmp_path: Path) -> None:
    rep = _make_tone(tmp_path / "rep.wav", 330, 0.5, 0.3)
    out = tmp_path / "o.wav"
    with pytest.raises(fx.AudioFxError, match="not found"):
        fx.splice_phrase(tmp_path / "gone.wav", out, start_ms=0, end_ms=500, replacement=rep)
    with pytest.raises(fx.AudioFxError, match="replacement file not found"):
        fx.splice_phrase(tone3, out, start_ms=0, end_ms=500, replacement=tmp_path / "gone.wav")
    with pytest.raises(fx.AudioFxError, match="start_ms"):
        fx.splice_phrase(tone3, out, start_ms=500, end_ms=500, replacement=rep)
    with pytest.raises(fx.AudioFxError, match="start_ms"):
        fx.splice_phrase(tone3, out, start_ms=900, end_ms=100, replacement=rep)
    with pytest.raises(fx.AudioFxError, match="start_ms"):
        fx.splice_phrase(tone3, out, start_ms=-5, end_ms=100, replacement=rep)
    with pytest.raises(fx.AudioFxError, match="past the end"):
        fx.splice_phrase(tone3, out, start_ms=1000, end_ms=3500, replacement=rep)
    with pytest.raises(fx.AudioFxError, match="crossfade_ms"):
        fx.splice_phrase(tone3, out, start_ms=0, end_ms=500, replacement=rep, crossfade_ms=-1)
    assert not out.exists()


def test_splice_rejects_non_audio_replacement(tone3: Path, tmp_path: Path) -> None:
    out = tmp_path / "o.wav"
    text = tmp_path / "notes.wav"
    text.write_text("not audio at all")
    with pytest.raises(fx.AudioFxError):
        fx.splice_phrase(tone3, out, start_ms=0, end_ms=500, replacement=text)
    video_only = tmp_path / "v.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=s=160x120:r=10:d=1", "-c:v", "mpeg4", str(video_only))
    with pytest.raises(fx.AudioFxError, match="no audio stream"):
        fx.splice_phrase(tone3, out, start_ms=0, end_ms=500, replacement=video_only)


def test_splice_rejects_silent_replacement(tone3: Path, tmp_path: Path) -> None:
    silent = tmp_path / "silent.wav"
    _ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1", str(silent))
    with pytest.raises(fx.AudioFxError, match="silent or too short"):
        fx.splice_phrase(tone3, tmp_path / "o.wav", start_ms=0, end_ms=500, replacement=silent)


WORDS = [("a", 0, 300), ("b", 400, 700), ("c", 800, 1100), ("d", 1200, 1500), ("e", 1600, 1900)]


def test_shift_after_drops_inside_and_shifts_after() -> None:
    out = fx.shift_after(WORDS, 800, 1500, 250)
    assert out == [("a", 0, 300), ("b", 400, 700), ("e", 1850, 2150)]


def test_shift_after_negative_delta_and_boundaries() -> None:
    out = fx.shift_after(WORDS, 700, 1200, -300)
    assert out == [("a", 0, 300), ("b", 400, 700), ("d", 900, 1200), ("e", 1300, 1600)]


def test_shift_after_overlapping_word_is_dropped() -> None:
    assert [w[0] for w in fx.shift_after(WORDS, 1000, 1300, 0)] == ["a", "b", "e"]


def test_shift_after_empty_and_does_not_mutate() -> None:
    assert fx.shift_after([], 0, 100, 5) == []
    words = list(WORDS)
    fx.shift_after(words, 0, 5000, 10)
    assert words == WORDS
