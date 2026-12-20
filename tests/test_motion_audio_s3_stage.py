"""Bounded private S3 audio snapshots; botocore stubs never contact AWS."""

import hashlib
import io
import uuid

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from video_studio.db import Upload, UploadStatus, session_scope
from video_studio.graphics.audio_stage import (
    _BLOCK,
    AudioStageError,
    _copy_s3_pinned,
    _copy_stream,
    stage_motion_audio,
)
from video_studio.graphics.motion_audio import AudioCue
from video_studio.ingest import MAX_AUDIO_BYTES, source_path
from video_studio.objectstore import S3ObjectStore, upload_key


@pytest.fixture
def s3_client():
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
    yield client
    client.close()


@pytest.mark.parametrize("case", ["valid", "wrong_digest", "wrong_size", "truncated", "oversize", "missing", "denied"])
def test_pinned_s3(tmp_path, s3_client, case):
    tenant, asset = uuid.uuid4(), uuid.uuid4()
    payload = b"audio fixture"
    digest = hashlib.sha256(payload).hexdigest()
    size = len(payload)
    body_bytes = {
        "truncated": payload[:-1],
        "oversize": payload + b"x",
        "wrong_digest": b"x" * size,
    }.get(case, payload)
    header = size + 1 if case == "wrong_size" else size
    raw = io.BytesIO(body_bytes)
    body = StreamingBody(raw, header)
    params = {"Bucket": "test-bucket", "Key": upload_key(tenant, asset)}
    dest = tmp_path / "snapshot"
    with Stubber(s3_client) as stub:
        if case in ("missing", "denied"):
            stub.add_client_error(
                "get_object",
                service_error_code="NoSuchKey" if case == "missing" else "AccessDenied",
                expected_params=params,
            )
        else:
            stub.add_response("get_object", {"Body": body, "ContentLength": header}, params)
        store = S3ObjectStore("test-bucket", client=s3_client)
        if case == "valid":
            _copy_s3_pinned(store, tenant, asset, dest, size, digest)
            assert dest.read_bytes() == payload
            assert dest.stat().st_mode & 0o777 == 0o400
        else:
            with pytest.raises(AudioStageError):
                _copy_s3_pinned(store, tenant, asset, dest, size, digest)
            if dest.exists():
                assert dest.stat().st_size <= size
        stub.assert_no_pending_responses()
    if case not in ("missing", "denied"):
        assert raw.closed


class TrackingStream(io.BytesIO):
    def read(self, n=-1):
        assert 0 < n <= _BLOCK
        return super().read(n)


def test_stream_bound(tmp_path):
    payload = b"x" * (_BLOCK + 7)
    dest = tmp_path / "out"
    with pytest.raises(AudioStageError, match="size changed"):
        _copy_stream(TrackingStream(payload), dest, _BLOCK + 6, hashlib.sha256(payload).hexdigest())
    assert dest.stat().st_size == _BLOCK


@pytest.mark.parametrize("size", [0, -1, True, MAX_AUDIO_BYTES + 1])
def test_invalid_size_before_request(tmp_path, size):
    with pytest.raises(AudioStageError, match="invalid audio upload size"):
        _copy_s3_pinned(None, uuid.uuid4(), uuid.uuid4(), tmp_path / "out", size, "0" * 64)


@pytest.mark.db
def test_stage_s3_authorizes_before_get_and_cleans_up(make_tenant, data_dir, tmp_path, s3_client):
    tenant, other = uuid.UUID(make_tenant()[0]), uuid.UUID(make_tenant()[0])
    asset = uuid.uuid4()
    payload = b"verified audio snapshot"
    digest = hashlib.sha256(payload).hexdigest()
    with session_scope() as db:
        db.add(
            Upload(
                id=asset,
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
    cue = AudioCue(asset_id=str(asset), asset_sha256=digest, end_frame=12)
    store = S3ObjectStore("test-bucket", client=s3_client)
    params = {"Bucket": "test-bucket", "Key": upload_key(tenant, asset)}
    # A local file with correct bytes must NOT rescue a failed S3 read.
    local = source_path(data_dir, tenant, asset)
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(payload)
    with session_scope() as db, Stubber(s3_client) as stub:
        with pytest.raises(AudioStageError, match="unavailable"):
            with stage_motion_audio(db, other, data_dir, tmp_path, (cue,), object_store=store):
                pytest.fail("cross-tenant asset accepted")
        with pytest.raises(AudioStageError, match="metadata"):
            wrong = cue.model_copy(update={"asset_sha256": "f" * 64})
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (wrong,), object_store=store):
                pytest.fail("wrong digest accepted")
        body = StreamingBody(io.BytesIO(payload), len(payload))
        stub.add_response("get_object", {"Body": body, "ContentLength": len(payload)}, params)
        with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue, cue), object_store=store) as staged:
            assert list(staged) == [str(asset)]
            dest = tmp_path / staged[str(asset)].asset.path
            assert dest.read_bytes() == payload
            assert dest != local
        assert not dest.exists()
        stub.add_client_error("get_object", service_error_code="NoSuchKey", expected_params=params)
        with pytest.raises(AudioStageError, match="object storage"):
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue,), object_store=store):
                pytest.fail("S3 error fell back to local bytes")
        assert list(tmp_path.iterdir()) == []
        db.get(Upload, asset).status = UploadStatus.DELETED
        db.flush()
        with pytest.raises(AudioStageError, match="unavailable"):
            with stage_motion_audio(db, tenant, data_dir, tmp_path, (cue,), object_store=store):
                pytest.fail("deleted asset accepted")
        stub.assert_no_pending_responses()
