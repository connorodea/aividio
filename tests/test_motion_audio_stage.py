"""Private motion audio staging: verified local bytes and tenant upload lookup."""

import hashlib
import os
import uuid

import pytest

from video_studio.db import Upload, UploadStatus, session_scope
from video_studio.graphics.audio_stage import AudioStageError, _copy_pinned, stage_motion_audio
from video_studio.graphics.motion_audio import AudioCue
from video_studio.ingest import source_path


def test_copy_pinned(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "dest"
    payload = b"audio fixture"
    source.write_bytes(payload)
    _copy_pinned(source, dest, len(payload), hashlib.sha256(payload).hexdigest())
    assert dest.read_bytes() == payload
    assert dest.stat().st_mode & 0o777 == 0o400
    source.write_bytes(b"changed bytes")
    assert dest.read_bytes() == payload


@pytest.mark.parametrize("case", ["digest", "size", "missing", "symlink", "fifo", "empty", "directory"])
def test_copy_refuses_changed_or_unsafe_source(tmp_path, case):
    source, dest = tmp_path / "source", tmp_path / "dest"
    payload = b"audio fixture"
    source.write_bytes(payload)
    size = len(payload)
    digest = hashlib.sha256(payload).hexdigest()
    if case == "digest":
        digest = "f" * 64
    elif case == "size":
        size += 1
    elif case == "empty":
        size = 0
    else:
        source.unlink()
        if case == "symlink":
            target = tmp_path / "target"
            target.write_bytes(payload)
            source.symlink_to(target)
        elif case == "fifo":
            os.mkfifo(source)
        elif case == "directory":
            source.mkdir()
    with pytest.raises(AudioStageError):
        _copy_pinned(source, dest, size, digest)


def _cue(upload_id, digest):
    return AudioCue(asset_id=str(upload_id), asset_sha256=digest, end_frame=12)


def test_empty_and_invalid_cues_do_not_query_db(tmp_path):
    with stage_motion_audio(None, uuid.uuid4(), tmp_path, tmp_path, ()) as staged:
        assert staged == {}
    with pytest.raises(AudioStageError, match="canonical upload id"):
        with stage_motion_audio(None, uuid.uuid4(), tmp_path, tmp_path, (_cue("not-uuid", "a" * 64),)):
            pytest.fail("invalid cue accepted")
    upload_id = uuid.uuid4()
    with pytest.raises(AudioStageError, match="conflicting"):
        with stage_motion_audio(
            None, uuid.uuid4(), tmp_path, tmp_path, (_cue(upload_id, "a" * 64), _cue(upload_id, "b" * 64))
        ):
            pytest.fail("conflicting cue accepted")


def test_stage_owned_ready_upload_and_cleanup(make_tenant, data_dir, tmp_path):
    tenant = uuid.UUID(make_tenant()[0])
    other = uuid.UUID(make_tenant()[0])
    upload_id = uuid.uuid4()
    # The row represents existing ingest's validated metadata; these synthetic
    # bytes exercise identity/staging, not audio decoding or ingest validation.
    payload = b"validated audio fixture"
    digest = hashlib.sha256(payload).hexdigest()
    source = source_path(data_dir, tenant, upload_id)
    source.parent.mkdir(parents=True)
    source.write_bytes(payload)
    with session_scope() as db:
        db.add(
            Upload(
                id=upload_id,
                tenant_id=tenant,
                filename="voice.wav",
                size_bytes=len(payload),
                received_bytes=len(payload),
                status=UploadStatus.READY,
                container="wav",
                duration_ms=1000,
                has_audio=True,
                sha256=digest,
            )
        )
    cue = _cue(upload_id, digest)
    with session_scope() as db:
        with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue, cue)) as staged:
            assert list(staged) == [str(upload_id)]
            entry = staged[str(upload_id)]
            assert entry.duration_ms == 1000
            dest = tmp_path / entry.asset.path
            assert dest.read_bytes() == payload
            assert entry.asset.sha256 == digest
            assert dest != source
        assert not dest.exists()
        with pytest.raises(AudioStageError, match="unavailable"):
            with stage_motion_audio(db, other, data_dir, tmp_path, (cue,)):
                pytest.fail("cross-tenant asset accepted")
        with pytest.raises(AudioStageError, match="metadata"):
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (_cue(upload_id, "f" * 64),)):
                pytest.fail("wrong digest accepted")
        with pytest.raises(RuntimeError, match="render failed"):
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue,)):
                raise RuntimeError("render failed")
        assert list(tmp_path.iterdir()) == []
        source.write_bytes(b"x" * len(payload))
        with pytest.raises(AudioStageError, match="content changed"):
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue,)):
                pytest.fail("tampered bytes accepted")
        assert list(tmp_path.iterdir()) == []
        db.get(Upload, upload_id).status = UploadStatus.DELETED
        db.flush()
        with pytest.raises(AudioStageError, match="unavailable"):
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue,)):
                pytest.fail("deleted upload accepted")
