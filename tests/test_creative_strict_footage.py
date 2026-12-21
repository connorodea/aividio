"""Real segment-level evidence for worker-selected, staged source footage."""

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio.graphics.video_clock import verify_video_cadence
from video_studio.render import RenderError, _run, _segment_cmd, xfade_frames
from video_studio.timeline import CutFx, Timeline, VisualClip

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")


def _fixture(path: Path, fps: int, frames: int) -> Path:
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
            str(frames),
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
    print(f"source {path.name} {path.stat().st_size} {hashlib.sha256(path.read_bytes()).hexdigest()}")
    return path


def _timeline(fps: int, transition: bool = False):
    clips = [VisualClip(asset_id="footage", start_ms=0, duration_ms=1000, motion="none")]
    if transition:
        clips.append(VisualClip(asset_id="next", start_ms=1000, duration_ms=1000, motion="none"))
    # No actual asset reads: segment helper receives the already-staged source path.
    # model_construct skips unrelated full timeline validation in this unit-level test.
    kwargs = dict(
        width=320,
        height=240,
        fps=fps,
        duration_ms=2000 if transition else 1000,
        assets=[],
        items=clips,
        cuts=[CutFx(at_ms=1000, name="fade", duration_ms=500)] if transition else [],
    )
    return Timeline.model_construct(**kwargs), clips


def _strict(tl, clip, source, frames, dest, kind="video", demuxer="mov"):
    from video_studio.render import _render_strict_video_segment

    return _render_strict_video_segment(tl, clip, source, kind, frames, dest, demuxer, 30)


@pytest.mark.parametrize("fps", [12, 24, 30, 60])
def test_strict_exact_source(tmp_path, fps):
    tl, clips = _timeline(fps)
    src = _fixture(tmp_path / "src.mp4", fps, fps)
    dest = tmp_path / "out.mp4"
    _strict(tl, clips[0], src, fps, dest)
    verify_video_cadence(dest, fps, fps, timeout_s=30)
    print(f"output {dest.stat().st_size} {hashlib.sha256(dest.read_bytes()).hexdigest()}")


@pytest.mark.parametrize("fps", [12, 24, 30, 60])
def test_legacy_loop_but_strict_refuses_short_source(tmp_path, fps):
    tl, clips = _timeline(fps)
    src = _fixture(tmp_path / "short.mp4", fps, fps // 2)
    legacy = tmp_path / "legacy.mp4"
    cmd = _segment_cmd(tl, clips[0], src, "video", fps, legacy, "mov")
    assert "-stream_loop" in cmd
    _run(cmd, 30)
    verify_video_cadence(legacy, fps, fps, timeout_s=30)
    print(f"legacy-loop-output {legacy.stat().st_size} {hashlib.sha256(legacy.read_bytes()).hexdigest()}")
    with pytest.raises(RenderError, match="requested segment and transition tail"):
        _strict(tl, clips[0], src, fps, tmp_path / "strict.mp4")


@pytest.mark.parametrize("fps", [12, 24, 30, 60])
def test_outgoing_transition_requires_actual_tail(tmp_path, fps):
    tl, clips = _timeline(fps, transition=True)
    d = xfade_frames(tl, clips)[0]
    assert d >= 2
    required = fps + d - d // 2
    short = _fixture(tmp_path / "no_tail.mp4", fps, fps)
    enough = _fixture(tmp_path / "with_tail.mp4", fps, required)
    with pytest.raises(RenderError, match="requested segment and transition tail"):
        _strict(tl, clips[0], short, required, tmp_path / "short.mp4")
    dest = tmp_path / "enough.mp4"
    _strict(tl, clips[0], enough, required, dest)
    verify_video_cadence(dest, required, fps, timeout_s=30)
    print(f"tail-output {required} frames {dest.stat().st_size} {hashlib.sha256(dest.read_bytes()).hexdigest()}")


@pytest.mark.parametrize("kind,demuxer", [("image", "image2"), ("video", "matroska")])
def test_strict_refuses_other_media_before_io(tmp_path, kind, demuxer):
    tl, clips = _timeline(12)
    with pytest.raises(RenderError, match="staged MP4/MOV"):
        _strict(tl, clips[0], tmp_path / "missing", 12, tmp_path / "out.mp4", kind, demuxer)


@pytest.mark.parametrize("frames", [0, 7201, True])
def test_strict_refuses_invalid_frame_budget(tmp_path, frames):
    tl, clips = _timeline(12)
    with pytest.raises(RenderError, match="frame count outside"):
        _strict(tl, clips[0], tmp_path / "missing", frames, tmp_path / "out.mp4")


@pytest.mark.parametrize("source_fps,output_fps", [(12, 30), (60, 24), (24, 60)])
def test_strict_resamples_verified_source(tmp_path, source_fps, output_fps):
    tl, clips = _timeline(output_fps)
    src = _fixture(tmp_path / "src.mp4", source_fps, source_fps)
    dest = tmp_path / "out.mp4"
    _strict(tl, clips[0], src, output_fps, dest)
    verify_video_cadence(dest, output_fps, output_fps, timeout_s=30)
    print(f"resampled-output {output_fps} frames {dest.stat().st_size} {hashlib.sha256(dest.read_bytes()).hexdigest()}")
