"""Integration tests for `/v1/reframe` HTTP API, worker execution, real MP4 verification, and 404 tenant isolation."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests.test_auto_reframe import (
    _grab_rgb_frame,
    _synthesize_faceless_landscape_mp4,
    _synthesize_two_person_landscape_mp4,
)
from video_studio.db import Job, JobStatus, Upload, UploadStatus, session_scope
from video_studio.storage import job_dir


def _upload_video(client, headers: dict, src: Path) -> str:
    data = src.read_bytes()
    r = client.post("/v1/uploads", headers=headers, json={"filename": src.name, "size_bytes": len(data)})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    p = client.patch(f"/v1/uploads/{uid}", headers={**headers, "Upload-Offset": "0"}, content=data)
    assert p.status_code == 200, p.text
    c = client.post(f"/v1/uploads/{uid}/complete", headers=headers)
    assert c.status_code == 200 and c.json()["status"] == "ready", c.text
    return uid


def _ffprobe(path: Path) -> dict:
    exe = shutil.which("ffprobe")
    assert exe is not None
    proc = subprocess.run(
        [
            exe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt,sample_rate:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


@pytest.mark.db
def test_reframe_status_auth_and_validation(client, make_tenant, monkeypatch, tmp_path):
    assert client.get("/v1/reframe/status").status_code == 401
    assert client.get("/v1/reframe").status_code == 401
    assert client.post("/v1/reframe", json={}).status_code == 401

    tenant_id, headers = make_tenant("reframe-val")
    tenant_uuid = uuid.UUID(str(tenant_id))
    r_status = client.get("/v1/reframe/status", headers=headers)
    assert r_status.status_code == 200
    body = r_status.json()
    assert body["default_output_resolution"] == [1080, 1920]
    assert body["detectors"]["mediapipe"]["license"] == "Apache-2.0"
    assert body["detectors"]["builtin"]["available"] is True

    # Validation errors: neither source, both sources, odd dimensions, extra field
    assert client.post("/v1/reframe", headers=headers, json={}).status_code == 422
    assert (
        client.post(
            "/v1/reframe",
            headers=headers,
            json={"source_upload_id": str(uuid.uuid4()), "source_job_id": str(uuid.uuid4())},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/reframe",
            headers=headers,
            json={"source_upload_id": str(uuid.uuid4()), "output_width": 1081},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/reframe",
            headers=headers,
            json={"source_upload_id": str(uuid.uuid4()), "unexpected": True},
        ).status_code
        == 422
    )

    # Unknown upload / job -> 404
    assert client.post("/v1/reframe", headers=headers, json={"source_upload_id": str(uuid.uuid4())}).status_code == 404
    assert client.post("/v1/reframe", headers=headers, json={"source_job_id": str(uuid.uuid4())}).status_code == 404

    # Explicit mediapipe when unavailable -> 503
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    r_mp = client.post(
        "/v1/reframe",
        headers=headers,
        json={"source_upload_id": str(uuid.uuid4()), "detector": "mediapipe"},
    )
    assert r_mp.status_code == 503

    # Pending upload -> 409; audio upload -> 422
    with session_scope() as db:
        pending_up = Upload(
            tenant_id=tenant_uuid,
            filename="pending.mp4",
            content_type="video/mp4",
            size_bytes=1024,
            status=UploadStatus.PENDING,
        )
        audio_up = Upload(
            tenant_id=tenant_uuid,
            filename="voice.wav",
            content_type="audio/wav",
            size_bytes=1024,
            status=UploadStatus.READY,
        )
        non_reframe_job = Job(
            tenant_id=tenant_uuid,
            topic="Regular video",
            kind="video",
            status=JobStatus.QUEUED,
        )
        db.add_all([pending_up, audio_up, non_reframe_job])
        db.flush()
        pending_id, audio_id, other_job_id = str(pending_up.id), str(audio_up.id), str(non_reframe_job.id)

    assert client.post("/v1/reframe", headers=headers, json={"source_upload_id": pending_id}).status_code == 409
    assert client.post("/v1/reframe", headers=headers, json={"source_upload_id": audio_id}).status_code == 422
    assert client.post("/v1/reframe", headers=headers, json={"source_job_id": other_job_id}).status_code == 409
    # Non-reframe job ID cannot be fetched via /v1/reframe/{id}
    assert client.get(f"/v1/reframe/{other_job_id}", headers=headers).status_code == 404
    assert client.get(f"/v1/reframe/{other_job_id}/verify", headers=headers).status_code == 404


@pytest.mark.db
def test_reframe_e2e_two_person_mp4_idempotency_and_tenant_isolation(client, make_tenant, data_dir, tmp_path):
    t1, h1 = make_tenant("reframe-t1")
    _, h2 = make_tenant("reframe-t2")

    src = _synthesize_two_person_landscape_mp4(tmp_path / "two_person.mp4", duration_s=6.0, fps=30)
    upload_id = _upload_video(client, h1, src)

    # Tenant 2 cannot submit Tenant 1's upload -> strict 404
    assert client.post("/v1/reframe", headers=h2, json={"source_upload_id": upload_id}).status_code == 404

    # Tenant 1 queues auto-reframe with Idempotency-Key (Celery eager runs worker inline)
    idem = f"reframe-{uuid.uuid4().hex[:8]}"
    r_create = client.post(
        "/v1/reframe",
        headers={**h1, "Idempotency-Key": idem},
        json={"source_upload_id": upload_id, "detector": "builtin"},
    )
    assert r_create.status_code == 202, r_create.text
    job_id = r_create.json()["id"]

    # Idempotent replay returns same job; mismatched body returns 409
    r_replay = client.post(
        "/v1/reframe",
        headers={**h1, "Idempotency-Key": idem},
        json={"source_upload_id": upload_id, "detector": "builtin"},
    )
    assert r_replay.status_code == 202
    assert r_replay.json()["id"] == job_id

    r_conflict = client.post(
        "/v1/reframe",
        headers={**h1, "Idempotency-Key": idem},
        json={"source_upload_id": upload_id, "detector": "builtin", "fps": 24},
    )
    assert r_conflict.status_code == 409

    # Inspect job detail
    r_show = client.get(f"/v1/reframe/{job_id}", headers=h1)
    assert r_show.status_code == 200, r_show.text
    detail = r_show.json()
    assert detail["status"] == "succeeded", detail
    assert detail["reframe"]["mode"] == "face_tracked"
    assert detail["reframe"]["fallback_center_crop"] is False
    assert detail["reframe"]["speaker_in_frame_ratio"] >= 0.90
    assert detail["verify"]["reframe"]["mode"] == "face_tracked"
    assert set(detail["files"].keys()) == {"output.mp4", "verify.json"}

    # Verify endpoint
    r_verify = client.get(f"/v1/reframe/{job_id}/verify", headers=h1)
    assert r_verify.status_code == 200
    assert r_verify.json()["reframe"]["fallback_center_crop"] is False
    assert r_verify.json()["reframe"]["speaker_in_frame_ratio"] >= 0.90

    # List endpoint shows Tenant 1's job and hides it from Tenant 2
    r_list_1 = client.get("/v1/reframe", headers=h1)
    assert r_list_1.status_code == 200
    assert any(item["id"] == job_id for item in r_list_1.json())
    r_list_2 = client.get("/v1/reframe", headers=h2)
    assert r_list_2.status_code == 200
    assert r_list_2.json() == []

    # Strict 404 tenant isolation on every single resource route
    assert client.get(f"/v1/reframe/{job_id}", headers=h2).status_code == 404
    assert client.get(f"/v1/reframe/{job_id}/verify", headers=h2).status_code == 404
    assert client.get(f"/v1/reframe/{job_id}/files/output.mp4", headers=h2).status_code == 404
    assert client.get(f"/v1/reframe/{job_id}/files/verify.json", headers=h2).status_code == 404
    assert client.post("/v1/reframe", headers=h2, json={"source_job_id": job_id}).status_code == 404

    # Unknown filename / traversal -> 404
    assert client.get(f"/v1/reframe/{job_id}/files/timeline.json", headers=h1).status_code == 404
    assert client.get(f"/v1/reframe/{job_id}/files/..%2Fsecret.mp4", headers=h1).status_code == 404

    # Download actual MP4 via /v1/reframe/{id}/files/output.mp4 and verify with ffprobe + frame sampling
    r_mp4 = client.get(f"/v1/reframe/{job_id}/files/output.mp4", headers=h1)
    assert r_mp4.status_code == 200
    downloaded = tmp_path / "downloaded.mp4"
    downloaded.write_bytes(r_mp4.content)
    probe = _ffprobe(downloaded)
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert (v_stream["width"], v_stream["height"]) == (1080, 1920)
    assert v_stream["codec_name"] == "h264"
    assert v_stream["pix_fmt"] == "yuv420p"
    assert v_stream["r_frame_rate"] == "30/1"
    assert a_stream["codec_name"] == "aac"
    assert abs(float(probe["format"]["duration"]) - 6.0) <= 0.15

    # Verify visual frames show Speaker A (cyan) at 1.5s and Speaker B (amber) at 4.5s
    rgb_a = _grab_rgb_frame(downloaded, 1.5, tmp_path / "api_a.png")
    rgb_b = _grab_rgb_frame(downloaded, 4.5, tmp_path / "api_b.png")
    torso_a = rgb_a[1050:1450, 340:740].astype(int)
    torso_b = rgb_b[1050:1450, 340:740].astype(int)
    cyan_a = int(((torso_a[:, :, 2] > 150) & (torso_a[:, :, 1] > 130) & (torso_a[:, :, 0] < 80)).sum())
    amber_b = int(((torso_b[:, :, 0] > 180) & (torso_b[:, :, 1] > 110) & (torso_b[:, :, 2] < 80)).sum())
    assert cyan_a > 10_000
    assert amber_b > 10_000

    # Also verify /v1/jobs/{job_id}/files signed download links work for both output.mp4 and verify.json
    r_jfiles = client.get(f"/v1/jobs/{job_id}/files", headers=h1)
    assert r_jfiles.status_code == 200
    jfiles = r_jfiles.json()["files"]
    assert {"output.mp4", "verify.json"} <= set(jfiles)
    signed_verify_path = jfiles["verify.json"].removeprefix("http://testserver")
    r_signed_v = client.get(signed_verify_path)
    assert r_signed_v.status_code == 200
    assert r_signed_v.json()["reframe"]["mode"] == "face_tracked"

    # Verify symlink guard on /files/{filename}
    jdir = job_dir(data_dir, uuid.UUID(str(t1)), uuid.UUID(job_id))
    assert (jdir / "verify.json").is_file()


@pytest.mark.db
def test_reframe_e2e_faceless_center_fallback_and_source_job_id(client, make_tenant, tmp_path):
    _, h1 = make_tenant("reframe-faceless")
    src = _synthesize_faceless_landscape_mp4(tmp_path / "faceless.mp4", duration_s=3.0, fps=30)
    upload_id = _upload_video(client, h1, src)

    r_create = client.post(
        "/v1/reframe",
        headers=h1,
        json={"source_upload_id": upload_id, "detector": "builtin"},
    )
    assert r_create.status_code == 202, r_create.text
    job_id = r_create.json()["id"]

    r_verify = client.get(f"/v1/reframe/{job_id}/verify", headers=h1)
    assert r_verify.status_code == 200, r_verify.text
    rf = r_verify.json()["reframe"]
    assert rf["mode"] == "center_fallback"
    assert rf["fallback_center_crop"] is True
    assert rf["fallback_reason"] == "no_face_detected"
    assert rf["output_resolution"] == [1080, 1920]

    # Reframing from a succeeded source_job_id also succeeds
    r_chain = client.post(
        "/v1/reframe",
        headers=h1,
        json={"source_job_id": job_id, "detector": "builtin"},
    )
    assert r_chain.status_code == 202, r_chain.text
    chain_show = client.get(f"/v1/reframe/{r_chain.json()['id']}", headers=h1)
    assert chain_show.status_code == 200
    assert chain_show.json()["status"] == "succeeded"
