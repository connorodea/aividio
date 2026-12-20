"""Canonical frame planning and staged footage binding (no external providers)."""

import hashlib
import subprocess
import uuid
from fractions import Fraction

import pytest

from tests.test_creative_video_stage import _upload
from video_studio.db import session_scope
from video_studio.graphics.video_clock import verify_video_cadence
from video_studio.graphics.video_stage import VideoStageError, stage_timeline_footage, timeline_footage_refs
from video_studio.render import RenderError, _render_strict_video_segment, _run, _xfade_base_cmd, visual_segment_plan
from video_studio.timeline import Asset, AudioClip, CutFx, Effects, Provenance, Timeline, VisualClip


def _asset(id, digest="a" * 64, kind="video", path=None):
    return Asset(
        id=id,
        kind=kind,
        path=path or f"{id}.mp4",
        sha256=digest,
        provenance=Provenance(source="upload", license="user", upload_id=id),
    )


def _timeline(assets, durations, fps=30, transitions=(), ids=None):
    cursor = 0
    items = []
    for asset_id, duration in zip(ids or [a.id for a in assets], durations, strict=True):
        items.append(VisualClip(asset_id=asset_id, start_ms=cursor, duration_ms=duration, motion="none"))
        cursor += duration
    return Timeline(
        width=320,
        height=240,
        fps=fps,
        duration_ms=cursor,
        assets=assets,
        items=items,
        cuts=[CutFx(at_ms=at, name="fade", duration_ms=duration) for at, duration in transitions],
    )


@pytest.mark.parametrize("fps", range(12, 61))
def test_frame_exact_prefix(fps):
    asset = _asset(str(uuid.uuid4()))
    tl = _timeline([asset], [round(1000 / fps)], fps=fps)
    assert timeline_footage_refs(tl, {asset.id: asset.sha256})[asset.id].required_ms == Fraction(1000, fps)


def test_outgoing_tail_not_incoming_head():
    a, b = _asset("a"), _asset("b")
    tl = _timeline([a, b], [1000, 1000], transitions=[(1000, 500)])
    assert visual_segment_plan(tl, tl.visuals()) == ([30, 30], [15], [0, 7], [8, 0])
    refs = timeline_footage_refs(tl, {a.id: a.sha256, b.id: b.sha256})
    assert refs[a.id].required_ms == Fraction(3800, 3)
    assert refs[b.id].required_ms == 1000


def test_repeated_source_uses_max_not_sum():
    a, b = _asset("a"), _asset("b")
    tl = _timeline([a, b], [1000, 1000, 2000], transitions=[(1000, 500)], ids=["a", "b", "a"])
    refs = timeline_footage_refs(tl, {a.id: a.sha256})
    assert refs[a.id].required_ms == 2000


def test_clamped_transition():
    a, b = _asset("a"), _asset("b")
    tl = _timeline([a, b], [1000, 200], transitions=[(1000, 1000)])
    assert visual_segment_plan(tl, tl.visuals()) == ([30, 6], [3], [0, 1], [2, 0])
    assert timeline_footage_refs(tl, {"a": a.sha256})["a"].required_ms == Fraction(3200, 3)


@pytest.mark.parametrize("case", ["missing", "digest", "kind", "audio", "gap", "subframe", "bounds", "beat_sync"])
def test_invalid_plan(case):
    a, b = _asset("a"), _asset("b")
    tl = _timeline([a, b], [1000, 1000])
    pins = {"a": a.sha256}
    if case == "missing":
        pins = {"not-present": a.sha256}
    if case == "digest":
        pins = {"a": "b" * 64}
    if case == "kind":
        tl.assets[0].kind = "image"
    if case == "audio":
        tl.items.append(AudioClip(asset_id="a", start_ms=0, duration_ms=100))
    if case == "gap":
        tl.items[1].start_ms += 1
    if case == "subframe":
        tl = _timeline([a, b], [1, 1000])
    if case == "bounds":
        tl = _timeline([a, b], [120000, 1000])
    if case == "beat_sync":
        tl.effects = Effects(seed="test", assets=[], beat_sync=True)
    with pytest.raises((VideoStageError, RenderError)):
        timeline_footage_refs(tl, pins)


def _media(path, fps, count):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=320x240:rate={fps}",
            "-frames:v",
            str(count),
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    payload = path.read_bytes()
    print(f"{path.name} {len(payload)} bytes sha256={hashlib.sha256(payload).hexdigest()}")
    return payload


@pytest.mark.parametrize("fps", [12, 24, 30, 60])
@pytest.mark.db
@pytest.mark.render
def test_real_one_frame_staged_prefix(tmp_path, data_dir, make_tenant, fps):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    payload = _media(tmp_path / "single.mp4", fps, 1)
    with session_scope() as db:
        uid, ref, _ = _upload(db, data_dir, tenant, payload, duration_ms=1000 // fps, has_audio=False)
        tl = _timeline([_asset(uid, ref.sha256, path="untrusted-placeholder.mp4")], [round(1000 / fps)], fps)
        with stage_timeline_footage(db, tenant, data_dir, root, tl, {uid: ref.sha256}) as (bound, strict):
            assert strict == frozenset({uid})
            assert tl.asset(uid).path == "untrusted-placeholder.mp4"
            path = root / bound.asset(uid).path
            assert path.read_bytes() == payload
            output = root / "segment.mp4"
            _render_strict_video_segment(bound, bound.visuals()[0], path, "video", 1, output, "mov", 30)
            verify_video_cadence(output, 1, fps, timeout_s=30)
        assert not path.exists()


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.db
@pytest.mark.render
def test_real_transition_binding(tmp_path, data_dir, make_tenant, short):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    fps = 30
    # 30 scene frames + 8 tail frames: incoming head of 7 is cloned.
    first = _media(tmp_path / "first.mp4", fps, 37 if short else 38)
    second = _media(tmp_path / "second.mp4", fps, 30)
    with session_scope() as db:
        a, ra, _ = _upload(db, data_dir, tenant, first, duration_ms=2000, has_audio=False)
        b, rb, _ = _upload(db, data_dir, tenant, second, duration_ms=1000, has_audio=False)
        tl = _timeline([_asset(a, ra.sha256), _asset(b, rb.sha256)], [1000, 1000], fps, [(1000, 500)])
        pins = {a: ra.sha256, b: rb.sha256}
        if short:
            with pytest.raises(VideoStageError):
                with stage_timeline_footage(db, tenant, data_dir, root, tl, pins):
                    pytest.fail("short outgoing transition source admitted")
            assert not list(root.iterdir())
            return
        with stage_timeline_footage(db, tenant, data_dir, root, tl, pins) as (bound, strict):
            frames, d, heads, tails = visual_segment_plan(bound, bound.visuals())
            segments = []
            for i, clip in enumerate(bound.visuals()):
                assert clip.asset_id in strict
                out = root / f"seg{i}.mp4"
                segments.append(out)
                _render_strict_video_segment(
                    bound, clip, root / bound.asset(clip.asset_id).path, "video", frames[i] + tails[i], out, "mov", 30
                )
            output = root / "base.mp4"
            _run(
                _xfade_base_cmd(
                    bound,
                    segments,
                    heads,
                    bound.cuts,
                    d,
                    [n + h + t for n, h, t in zip(frames, heads, tails, strict=True)],
                    output,
                ),
                30,
            )
            verify_video_cadence(output, 60, 30, timeout_s=30)
            print(
                f"{output.name} {output.stat().st_size} bytes sha256={hashlib.sha256(output.read_bytes()).hexdigest()}"
            )


def test_empty_pins_preserve_legacy():
    a = _asset("a")
    tl = _timeline([a], [1000])
    tl.effects = Effects(seed="test", assets=[], beat_sync=True)
    with stage_timeline_footage(None, uuid.uuid4(), None, None, tl, {}) as (bound, strict):
        assert not strict and bound == tl and bound is not tl
        bound.assets[0].path = "changed"
        assert tl.assets[0].path != "changed"
