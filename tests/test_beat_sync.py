"""Beat-synced cuts in the renderer (UPS-680): opt-in snapping of scene boundaries to the music bed."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from video_studio.effects import EffectAsset, Effects, MusicFx, beat_snapped_timeline
from video_studio.timeline import Asset, CutFx, Provenance, Timeline, VisualClip

PROV = Provenance(source="unit-test", license="CC0-1.0")
SHA = "0" * 64
SR = 22050


def _click_wav(path: Path, seconds: float = 10.0, bpm: float = 120.0) -> Path:
    rng = np.random.default_rng(3)
    out = rng.normal(0.0, 0.005, int(seconds * SR))
    t = np.arange(int(0.02 * SR)) / SR
    click = 0.9 * np.sin(2 * np.pi * 1000 * t) * np.exp(-t / 0.004)
    k = 1
    while k * 60.0 / bpm < seconds - 0.05:
        s = int(round(k * 60.0 / bpm * SR))
        out[s : s + click.size] += click
        k += 1
    pcm = (np.clip(out, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return path


def _timeline(starts: list[int], duration_ms: int, music: MusicFx | None, beat_sync: bool) -> Timeline:
    assets = [
        Asset(id=f"img{i}", kind="image", path=f"{i}.png", sha256=SHA, provenance=PROV) for i in range(len(starts))
    ]
    bounds = [*starts, duration_ms]
    items = [VisualClip(asset_id=f"img{i}", start_ms=s, duration_ms=bounds[i + 1] - s) for i, s in enumerate(starts)]
    effects = Effects(
        seed="s",
        assets=[EffectAsset(id="bed", kind="music", path="bed.wav", sha256=SHA, duration_ms=10_000, provenance=PROV)],
        music=music,
        beat_sync=beat_sync,
    )
    cuts = [CutFx(at_ms=s, name="fade") for s in starts[1:]]
    return Timeline(duration_ms=duration_ms, assets=assets, items=items, effects=effects, cuts=cuts)


def _fx(tl: Timeline) -> Effects:
    assert tl.effects is not None
    return tl.effects


def test_beat_sync_is_off_by_default():
    assert Effects(seed="s", assets=[]).beat_sync is False


def test_beat_sync_moves_scene_boundaries_and_cut_marks_onto_beats(tmp_path):
    root = tmp_path
    _click_wav(root / "bed.wav")
    tl = _timeline([0, 1130, 2880], 4000, MusicFx(asset_id="bed", offset_ms=0), beat_sync=True)

    out = beat_snapped_timeline(tl, _fx(tl), root)

    # Beats are found to within a few ms; 30 ms is the tolerance the beat detector is held to.
    starts = [v.start_ms for v in out.visuals()]
    assert starts[0] == 0
    assert abs(starts[1] - 1000) <= 30 and abs(starts[2] - 3000) <= 30
    assert [v.duration_ms for v in out.visuals()] == [starts[1], starts[2] - starts[1], 4000 - starts[2]]
    assert sorted(c.at_ms for c in out.cuts) == starts[1:]
    assert out.duration_ms == tl.duration_ms


def test_beat_sync_reads_beats_from_the_music_offset(tmp_path):
    # The bed starts 250 ms into its track, so timeline beats fall at 0.25, 0.75, 1.25 ...
    _click_wav(tmp_path / "bed.wav")
    tl = _timeline([0, 1300, 3000], 4000, MusicFx(asset_id="bed", offset_ms=250), beat_sync=True)

    out = beat_snapped_timeline(tl, _fx(tl), tmp_path)

    starts = [v.start_ms for v in out.visuals()]
    assert starts[0] == 0 and starts[2] == 3000
    assert abs(starts[1] - 1250) <= 30  # without the offset the beats would be at 1.0 and 1.5 s


def test_beat_sync_off_returns_the_timeline_unchanged(tmp_path):
    _click_wav(tmp_path / "bed.wav")
    tl = _timeline([0, 1130, 2880], 4000, MusicFx(asset_id="bed", offset_ms=0), beat_sync=False)

    assert beat_snapped_timeline(tl, _fx(tl), tmp_path) is tl


def test_beat_sync_without_music_or_root_returns_the_timeline_unchanged(tmp_path):
    _click_wav(tmp_path / "bed.wav")
    no_music = _timeline([0, 1130, 2880], 4000, None, beat_sync=True)
    with_music = _timeline([0, 1130, 2880], 4000, MusicFx(asset_id="bed", offset_ms=0), beat_sync=True)

    assert beat_snapped_timeline(no_music, _fx(no_music), tmp_path) is no_music
    assert beat_snapped_timeline(with_music, _fx(with_music), None) is with_music
    assert beat_snapped_timeline(with_music, None, tmp_path) is with_music


def test_beat_sync_unreadable_music_keeps_the_cuts(tmp_path):
    # No file at all: the renderer must still render, with the cuts where the job put them.
    tl = _timeline([0, 1130, 2880], 4000, MusicFx(asset_id="bed", offset_ms=0), beat_sync=True)

    assert beat_snapped_timeline(tl, _fx(tl), tmp_path) is tl
