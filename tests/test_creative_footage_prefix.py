"""Real media controls for the staged footage decoded-prefix gate."""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from pathlib import Path

import pytest

from tests.test_creative_video_stage import _upload
from video_studio.db import session_scope
from video_studio.graphics.video_stage import FootageRef, VideoStageError, stage_motion_footage
from video_studio.ingest import ffprobe

pytestmark = [pytest.mark.db, pytest.mark.render]


def _encode(path: Path, rate: str, filter_spec: str | None = None) -> bytes:
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"testsrc2=s=320x240:r={rate}:d=2"]
    if filter_spec:
        cmd += ["-vf", filter_spec]
    cmd += [
        "-fps_mode",
        "passthrough",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-bf",
        "2",
        "-pix_fmt",
        "yuv420p",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    data = path.read_bytes()
    stream = ffprobe(path, demuxer="mov")["streams"][0]
    print(
        f"{path.name} bytes={len(data)} sha256={hashlib.sha256(data).hexdigest()} "
        f"rate={stream['r_frame_rate']} avg={stream['avg_frame_rate']} "
        f"duration_ts={stream['duration_ts']} time_base={stream['time_base']}"
    )
    return data


@pytest.mark.parametrize(
    "rate,ms",
    [
        ("12", 1),
        ("12", 500),
        ("12", 501),
        ("12", 2000),
        ("24", 1999),
        ("24000/1001", 2000),
        ("30000/1001", 2000),
        ("60", 2000),
    ],
)
def test_contiguous_prefix(make_tenant, data_dir, tmp_path, rate, ms):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    payload = _encode(tmp_path / "valid.mp4", rate)
    with session_scope() as db:
        uid, ref, _ = _upload(db, data_dir, tenant, payload)
        with stage_motion_footage(db, tenant, data_dir, root, {uid: FootageRef(ref.sha256, ms)}) as staged:
            assert staged[uid].asset.sha256 == ref.sha256
            assert staged[uid].duration_ms == ms
        assert not list(root.iterdir())


@pytest.mark.parametrize("dropped", [1, 5, 12, 22])
def test_missing_interior_frame_rejected(make_tenant, data_dir, tmp_path, dropped):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    path = tmp_path / "gap.mp4"
    payload = _encode(path, "12", f"select='not(eq(n,{dropped}))'")
    stream = ffprobe(path, demuxer="mov")["streams"][0]
    assert int(stream["nb_frames"]) == 23
    with session_scope() as db:
        uid, ref, _ = _upload(db, data_dir, tenant, payload)
        with pytest.raises(VideoStageError):
            with stage_motion_footage(
                db, tenant, data_dir, root, {uid: FootageRef(ref.sha256, 1900 if dropped == 22 else 2000)}
            ):
                pytest.fail("metadata-only admission accepted an interior frame gap")
        assert not list(root.iterdir())


def test_gap_after_requested_prefix_is_not_needed(make_tenant, data_dir, tmp_path):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    payload = _encode(tmp_path / "later-gap.mp4", "12", "select='not(eq(n,12))'")
    with session_scope() as db:
        uid, ref, _ = _upload(db, data_dir, tenant, payload)
        with stage_motion_footage(db, tenant, data_dir, root, {uid: FootageRef(ref.sha256, 500)}) as staged:
            assert staged[uid].duration_ms == 500
        assert not list(root.iterdir())


def test_unsupported_rate_refused(make_tenant, data_dir, tmp_path):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    payload = _encode(tmp_path / "high-rate.mp4", "120")
    with session_scope() as db:
        uid, ref, _ = _upload(db, data_dir, tenant, payload)
        with pytest.raises(VideoStageError):
            with stage_motion_footage(db, tenant, data_dir, root, {uid: FootageRef(ref.sha256, 500)}):
                pytest.fail("unsupported frame rate admitted")
        assert not list(root.iterdir())
