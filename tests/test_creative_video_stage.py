"""Pinned footage staging acceptance; no provider calls or public artifacts."""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from video_studio.db import Upload, UploadStatus, session_scope
from video_studio.graphics import video_stage
from video_studio.graphics.video_stage import FootageRef, VideoStageError, stage_motion_footage
from video_studio.ingest import source_path

pytestmark = [pytest.mark.db, pytest.mark.render]


@pytest.fixture
def footage(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")

    def make(name, *, duration=2, dual=False):
        out = tmp_path / f"{name}.mp4"
        args = [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"color=c=red:s=320x240:r=12:d={duration}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
        ]
        if dual:
            args += ["-map", "0:v:0"]
        subprocess.run(
            args + ["-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        payload = out.read_bytes()
        print(f"{name}: {len(payload)} bytes sha256={hashlib.sha256(payload).hexdigest()}")
        return payload

    return make


def _upload(db, data_dir, tenant, payload, **changes):
    uid = uuid.uuid4()
    digest = hashlib.sha256(payload).hexdigest()
    path = source_path(data_dir, tenant, uid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    fields = dict(
        id=uid,
        tenant_id=tenant,
        filename="clip.mp4",
        status=UploadStatus.READY,
        container="mov",
        size_bytes=len(payload),
        received_bytes=len(payload),
        duration_ms=2000,
        width=320,
        height=240,
        has_audio=True,
        sha256=digest,
    )
    fields.update(changes)
    db.add(Upload(**fields))
    db.flush()
    return str(uid), FootageRef(digest, 2000), path


class FakeStore:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    @contextmanager
    def open_upload(self, tenant_id, upload_id, *, expected_size):
        self.calls.append((tenant_id, upload_id, expected_size))
        with io.BytesIO(self.payload) as stream:
            yield stream


@pytest.mark.parametrize("backend", ["local", "s3"])
def test_snapshot(make_tenant, data_dir, tmp_path, footage, backend):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    payload = footage("valid")
    with session_scope() as db:
        uid, ref, path = _upload(db, data_dir, tenant, payload)
        store = FakeStore(payload) if backend == "s3" else None
        if store:
            path.unlink()  # prove S3-only path
        with stage_motion_footage(db, tenant, data_dir, root, {uid: ref}, object_store=store) as assets:
            entry = assets[uid]
            staged = root / entry.asset.path
            assert entry.duration_ms == 2000
            assert entry.asset.sha256 == ref.sha256 and entry.asset.kind == "video"
            assert entry.asset.provenance.upload_id == uid
            assert staged.read_bytes() == payload
            assert staged.stat().st_mode & 0o777 == 0o400
        assert not staged.exists() and not list(root.iterdir())
        if store:
            assert store.calls == [(tenant, uuid.UUID(uid), len(payload))]


@pytest.mark.parametrize(
    "case",
    [
        "other_tenant",
        "deleted",
        "pending",
        "digest",
        "size",
        "changed",
        "symlink",
        "s3_changed",
        "short_track",
        "dual_track",
        "dimension",
        "bad_id",
        "bad_ref",
        "aggregate",
        "wrong_extension",
        "s3_truncated",
    ],
)
def test_refuses_unsafe_source(make_tenant, data_dir, tmp_path, footage, monkeypatch, case):
    tenant = uuid.UUID(make_tenant()[0])
    other = uuid.UUID(make_tenant()[0]) if case == "other_tenant" else tenant
    root = tmp_path / "job"
    root.mkdir()
    payload = footage(case, duration=1 if case == "short_track" else 2, dual=case == "dual_track")
    fields = {}
    if case == "deleted":
        fields["deleted_at"] = datetime.now(UTC)
    if case == "pending":
        fields["status"] = UploadStatus.PENDING
    if case == "size":
        fields["received_bytes"] = len(payload) - 1
    if case == "dimension":
        fields["width"] = 640
    if case == "wrong_extension":
        fields["filename"] = "clip.webm"
    with session_scope() as db:
        uid, ref, path = _upload(db, data_dir, other, payload, **fields)
        store = None
        refs = {uid: ref}
        if case == "digest":
            refs[uid] = FootageRef("0" * 64, 2000)
        if case == "bad_id":
            refs = {uid.upper(): ref}
        if case == "bad_ref":
            refs[uid] = FootageRef(ref.sha256, True)
        if case == "changed":
            path.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
        if case == "symlink":
            target = tmp_path / "linked"
            target.write_bytes(payload)
            path.unlink()
            path.symlink_to(target)
        if case == "s3_changed":
            store = FakeStore(bytes([payload[0] ^ 1]) + payload[1:])
        if case == "s3_truncated":
            store = FakeStore(payload[:-1])
        if case == "aggregate":
            uid2, ref2, _ = _upload(db, data_dir, tenant, payload)
            refs[uid2] = ref2
            monkeypatch.setattr(video_stage, "MAX_STAGED_VIDEO_BYTES", len(payload) + 1)
        with pytest.raises(VideoStageError):
            with stage_motion_footage(db, tenant, data_dir, root, refs, object_store=store):
                pytest.fail("unsafe footage yielded")
        assert not list(root.iterdir())


def test_empty_does_not_access_db(tmp_path):
    with stage_motion_footage(None, uuid.uuid4(), tmp_path, tmp_path, {}) as assets:
        assert assets == {}


def test_two_sources_and_shorter_prefix(make_tenant, data_dir, tmp_path, footage):
    tenant = uuid.UUID(make_tenant()[0])
    root = tmp_path / "job"
    root.mkdir()
    with session_scope() as db:
        first, ref1, _ = _upload(db, data_dir, tenant, footage("first", duration=1))
        second, ref2, _ = _upload(db, data_dir, tenant, footage("second"))
        refs = {first: FootageRef(ref1.sha256, 1000), second: ref2}
        with stage_motion_footage(db, tenant, data_dir, root, refs) as assets:
            assert set(assets) == set(refs)
            assert assets[first].duration_ms == 1000
            assert assets[second].duration_ms == 2000
            assert assets[first].asset.path != assets[second].asset.path
        assert not list(root.iterdir())
