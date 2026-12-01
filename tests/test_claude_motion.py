"""Cue sheet interoperability and real decoded picture transitions."""

import argparse
import json
import subprocess

import pytest
from PIL import Image

from video_studio.production.motion import apply_windows, register
from video_studio.render import render
from video_studio.timeline import Asset, CutFx, EffectAsset, Effects, Timeline, TransitionFx, VisualClip


@pytest.fixture
def timeline():
    assets = [
        Asset(id=f"v{i}", path=f"v{i}.png", kind="image", sha256="0", provenance={"source": "test", "license": "CC0"})
        for i in range(3)
    ]
    items = [
        VisualClip(asset_id=a.id, start_ms=i * 1000, duration_ms=1000, motion="none") for i, a in enumerate(assets)
    ]
    return Timeline(width=240, height=240, fps=24, duration_ms=3000, assets=assets, items=items)


def test_applies_upstream_named_seconds_to_every_boundary_and_keeps_source(timeline, tmp_path):
    source, cues, out = (tmp_path / key for key in ("input.json", "claude.json", "output.json"))
    raw = timeline.model_dump_json()
    source.write_text(raw)
    cues.write_text(
        json.dumps(
            {"duration": 22, "s1": {"flipStart": 3.72, "flipEnd": 4.4}, "s4": {"irisIn": 16.4, "irisOut": 16.95}}
        )
    )
    p = argparse.ArgumentParser()
    register(p.add_subparsers())
    args = p.parse_args(
        [
            "motion-cuts",
            str(source),
            str(cues),
            str(out),
            "--window",
            "motion-dissolve",
            "s1.flipStart",
            "s1.flipEnd",
            "--window",
            "motion-iris",
            "s4.irisIn",
            "s4.irisOut",
        ]
    )
    assert args.func(args) == 0
    obj = Timeline.model_validate_json(out.read_text())
    assert [c.model_dump() for c in obj.cuts] == [
        {"at_ms": 1000, "name": "motion-dissolve", "duration_ms": 680},
        {"at_ms": 2000, "name": "motion-iris", "duration_ms": 550},
    ]
    assert obj.items == timeline.items and obj.assets == timeline.assets
    assert source.read_text() == raw
    assert args.func(args) == 1


@pytest.mark.parametrize(
    "sheet",
    [
        {"duration": 2, "s": None, "e": 1},
        {"duration": 2, "s": True, "e": 1},
        {"duration": 2, "s": 0, "e": float("nan")},
        {"duration": 2, "s": 1.5, "e": 1},
        {"duration": 2, "s": 0.5, "e": 3},
        {"duration": 40, "s": 0, "e": 30},
    ],
)
def test_invalid_timing_refused(timeline, sheet):
    with pytest.raises(ValueError):
        apply_windows(timeline, sheet, [("motion-iris", "s", "e")])


def test_cannot_emit_an_invisible_cut(timeline):
    tiny = [
        VisualClip(asset_id="v0", start_ms=0, duration_ms=45),
        VisualClip(asset_id="v1", start_ms=45, duration_ms=2955),
    ]
    with pytest.raises(ValueError, match="too short"):
        apply_windows(
            timeline.model_copy(update={"items": tiny}), {"duration": 5, "a": 2, "b": 2.5}, [("motion-iris", "a", "b")]
        )


@pytest.mark.render
def test_missing_pack_gets_eased_native_fallback_and_iris_reveals_from_centre(timeline, tmp_path):
    colors = [(177, 94, 52), (46, 122, 135), (97, 76, 144)]
    for asset, color in zip(timeline.assets, colors, strict=True):
        Image.new("RGB", (240, 240), color).save(tmp_path / asset.path)
    pack = Effects(
        seed="test",
        assets=[
            EffectAsset(
                id="missing",
                kind="transition",
                path="missing.mov",
                sha256="0",
                provenance=timeline.assets[0].provenance,
            )
        ],
        transitions=[TransitionFx(asset_id="missing", start_ms=750, duration_ms=500, blend="screen")],
    )
    tl = timeline.model_copy(update={"effects": pack, "cuts": [CutFx(at_ms=2000, name="motion-iris")]})
    out = render(tl, tmp_path, tmp_path / "work", tmp_path / "out.mp4", effects_root=tmp_path)
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(out),
            "-vf",
            "scale=30:30",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
    )
    assert len(raw) == 72 * 30 * 30 * 3

    def pixel(frame, x=15, y=15):
        offset = ((frame * 30 + y) * 30 + x) * 3
        return tuple(raw[offset : offset + 3])

    # At +/- a quarter window the eased curve differs from a linear fade by ~12 red levels.
    a, b = pixel(12), pixel(36)
    for frame, k in ((21, 0.15625), (24, 0.5), (27, 0.84375)):
        expect = tuple(start + (end - start) * k for start, end in zip(a, b, strict=True))
        assert pixel(frame) == pytest.approx(expect, abs=5)
    assert pixel(48) == pytest.approx(pixel(60), abs=4)
    assert pixel(48, 1, 1) == pytest.approx(pixel(36, 1, 1), abs=4)


@pytest.mark.render
def test_pack_transition_moves_with_beat_snapped_boundary_in_output(timeline, tmp_path, monkeypatch):
    import hashlib

    from video_studio.effects import beat_snapped_timeline
    from video_studio.timeline import MusicFx, SfxFx

    for asset, color in zip(timeline.assets, [(59, 72, 64), (55, 61, 98), (73, 58, 39)], strict=True):
        Image.new("RGB", (240, 240), color).save(tmp_path / asset.path)
    bed = tmp_path / "bed.wav"
    flash = tmp_path / "flash.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=350:duration=3", str(bed)], check=True
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=white:s=240x240:r=24:d=0.5", str(flash)], check=True
    )
    assets = [
        EffectAsset(
            id=name,
            kind=kind,
            path=path.name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            provenance=timeline.assets[0].provenance,
        )
        for name, kind, path in (("music", "music", bed), ("accent", "sfx", bed), ("flash", "transition", flash))
    ]
    pack = Effects(
        seed="audio",
        assets=assets,
        music=MusicFx(asset_id="music", offset_ms=0),
        beat_sync=True,
        transitions=[TransitionFx(asset_id="flash", start_ms=1450, duration_ms=100, blend="screen")],
        sfx=[SfxFx(asset_id="accent", start_ms=1450, duration_ms=150)],
    )
    tl = timeline.model_copy(
        update={
            "effects": pack,
            "items": [
                VisualClip(asset_id="v0", start_ms=0, duration_ms=1500, motion="none"),
                VisualClip(asset_id="v1", start_ms=1500, duration_ms=1500, motion="none"),
            ],
        }
    )
    monkeypatch.setattr("video_studio.effects.beat_times", lambda path: [1.7])
    retimed = beat_snapped_timeline(tl, pack, tmp_path)
    assert retimed.visuals()[1].start_ms == 1700
    assert retimed.effects.transitions[0].start_ms == 1650 and retimed.effects.sfx[0].start_ms == 1650
    assert not retimed.cuts and retimed.effects.covers_cut(1700)
    out = render(tl, tmp_path, tmp_path / "work", tmp_path / "out.mp4", effects_root=tmp_path)
    gray = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-xerror", "-i", str(out), "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "-"]
    )
    assert len(gray) == 72 and gray[36] < 110 and gray[41] > 220 and gray[46] < 110
