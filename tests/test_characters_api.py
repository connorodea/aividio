"""API, job-reuse, GraphQL, and tenant-isolation integration tests for VS-10-008."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from tests.test_characters import VALID_CONSENT, _make_sample_png
from video_studio.anim.rig import RIGS_DIR
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope
from video_studio.jobs import execute as execute_job
from video_studio.storage import job_dir

pytestmark = pytest.mark.db


def _ffprobe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _mean_volume_db(path: Path) -> float:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc.stderr)
    assert m is not None
    return float(m.group(1))


def test_character_trained_once_reused_across_two_rendered_jobs(client, make_tenant, monkeypatch):
    """End-to-end API proof: train a character ONCE, render TWO separate real MP4 jobs reusing it."""
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_id, auth = make_tenant(f"char-reuse-{uuid.uuid4().hex[:8]}")

    # 1. Discover built-in VS-14 commercial-safe rigs
    rigs_resp = client.get("/v1/characters/rigs", headers=auth)
    assert rigs_resp.status_code == 200, rigs_resp.text
    assert any(r["rig_id"] == "bobbin" for r in rigs_resp.json())

    # 2. Create character & verify untrained character is refused on POST /v1/jobs
    create_resp = client.post(
        "/v1/characters",
        json={
            "name": "Professor Bobbin",
            "kind": "rig",
            "rig_id": "bobbin",
            "appearance_notes": "Warm studio lighting, crisp outlines",
        },
        headers=auth,
    )
    assert create_resp.status_code == 201, create_resp.text
    char = create_resp.json()
    char_id = char["id"]
    assert char["training_status"] == "draft"

    untrained_job = client.post(
        "/v1/jobs",
        json={"topic": "Why clouds float", "character_id": char_id},
        headers=auth,
    )
    assert untrained_job.status_code == 422

    # 3. Train ONCE (idempotent second call does not retrain)
    t1 = client.post(f"/v1/characters/{char_id}/train", json={}, headers=auth)
    assert t1.status_code == 200, t1.text
    assert t1.json()["retrained"] is True
    assert t1.json()["character"]["training_status"] == "ready"
    assert t1.json()["character"]["training_version"] == 1
    identity_hash = t1.json()["character"]["identity_hash"]
    assert identity_hash and len(identity_hash) == 64

    t2 = client.post(f"/v1/characters/{char_id}/train", json={}, headers=auth)
    assert t2.status_code == 200
    assert t2.json()["retrained"] is False
    assert t2.json()["character"]["training_version"] == 1
    assert t2.json()["character"]["identity_hash"] == identity_hash

    # Pose sheet is downloadable PNG
    sheet = client.get(f"/v1/characters/{char_id}/pose-sheet", headers=auth)
    assert sheet.status_code == 200
    assert sheet.headers["content-type"] == "image/png"
    assert sheet.content.startswith(b"\x89PNG\r\n\x1a\n")

    # 4. Create & render TWO distinct jobs reusing the exact same trained character
    job_ids: list[str] = []
    for idx, topic in enumerate(("How rain forms", "How rainbows bend light"), start=1):
        resp = client.post(
            "/v1/jobs",
            json={
                "topic": topic,
                "character_id": char_id,
                "script": f"Episode {idx}. {topic} explained simply.",
            },
            headers={**auth, "Idempotency-Key": f"char-job-{idx}-{uuid.uuid4().hex[:6]}"},
        )
        assert resp.status_code == 202, resp.text
        data = resp.json()
        assert data["options"]["character"]["id"] == char_id
        assert data["options"]["character"]["identity_hash"] == identity_hash
        job_ids.append(data["id"])
        execute_job(uuid.UUID(data["id"]), get_settings(), None, final_attempt=True)

        with session_scope() as db:
            job = db.get(Job, uuid.UUID(data["id"]))
            assert job is not None and job.status == JobStatus.SUCCEEDED
            assert job.result["character_id"] == char_id
            assert job.result["character_identity_hash"] == identity_hash

        out_mp4 = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(data["id"])) / "output.mp4"
        assert out_mp4.is_file()
        info = _ffprobe(out_mp4)
        v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
        a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert v_streams[0]["codec_name"] == "h264"
        assert int(v_streams[0]["width"]) == 1080 and int(v_streams[0]["height"]) == 1920
        assert a_streams[0]["codec_name"] == "aac"
        assert _mean_volume_db(out_mp4) > -50.0

    # 5. Character tracks dynamic reuse count without ever retraining
    final_char = client.get(f"/v1/characters/{char_id}", headers=auth)
    assert final_char.status_code == 200
    assert final_char.json()["training_version"] == 1
    assert final_char.json()["jobs_used_count"] == 2
    assert set(final_char.json()["recent_job_ids"]) == set(job_ids)


def test_photo_effects_upload_and_character_source_api(client, make_tenant):
    _, auth = make_tenant(f"pe-{uuid.uuid4().hex[:8]}")

    presets = client.get("/v1/photo-effects/presets", headers=auth)
    assert presets.status_code == 200
    assert any(p["id"] == "parallax_drift" for p in presets.json())

    img_bytes = _make_sample_png(640, 960)

    # Negative: multipart upload depicting a real person without consent -> 422
    no_consent = client.post(
        "/v1/photo-effects/upload",
        files={"file": ("person.png", img_bytes, "image/png")},
        data={"effect": "cinematic_push", "duration_s": "3.0", "depicts_real_person": "true"},
        headers=auth,
    )
    assert no_consent.status_code == 422

    # Positive: multipart upload with valid consent -> real verified MP4
    ok_upload = client.post(
        "/v1/photo-effects/upload",
        files={"file": ("person.png", img_bytes, "image/png")},
        data={
            "effect": "parallax_drift",
            "duration_s": "3.0",
            "aspect": "vertical",
            "fps": "30",
            "caption_text": "One Photo To Motion",
            "depicts_real_person": "true",
            "consent_who": VALID_CONSENT["who"],
            "consent_when": VALID_CONSENT["when"],
            "consent_scope": VALID_CONSENT["scope"],
            "consent_attested_by": VALID_CONSENT["attested_by"],
        },
        headers=auth,
    )
    assert ok_upload.status_code == 201, ok_upload.text
    clip = ok_upload.json()
    clip_id = clip["id"]
    assert clip["width"] == 1080 and clip["height"] == 1920
    assert clip["motion"] == "parallax"
    assert clip["verify"]["width"] == 1080 and clip["verify"]["height"] == 1920

    # Download MP4 and verify.json
    dl_mp4 = client.get(f"/v1/photo-effects/{clip_id}/files/output.mp4", headers=auth)
    assert dl_mp4.status_code == 200
    assert dl_mp4.headers["content-type"] == "video/mp4"
    assert len(dl_mp4.content) > 5000

    dl_verify = client.get(f"/v1/photo-effects/{clip_id}/files/verify.json", headers=auth)
    assert dl_verify.status_code == 200
    assert dl_verify.json()["width"] == 1080

    # Positive: create a photo-effect clip directly from a trained character via JSON route
    c_resp = client.post(
        "/v1/characters",
        json={"name": "Stilt Star", "kind": "rig", "rig_id": "stilt"},
        headers=auth,
    )
    cid = c_resp.json()["id"]
    assert client.post(f"/v1/characters/{cid}/train", json={}, headers=auth).status_code == 200

    from_char = client.post(
        "/v1/photo-effects",
        json={"character_id": cid, "effect": "noir_push", "duration_s": 2.5, "aspect": "vertical", "fps": 30},
        headers=auth,
    )
    assert from_char.status_code == 201, from_char.text
    assert from_char.json()["character_id"] == cid
    assert from_char.json()["effect"] == "noir_push"


def test_tenant_isolation_404_for_every_character_and_photo_effect_route(client, make_tenant, monkeypatch):
    """Tenant B MUST receive 404 (never 403 or 200) on every new character and photo-effect endpoint."""
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, auth_a = make_tenant(f"iso-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"iso-b-{uuid.uuid4().hex[:8]}")

    # Tenant A creates & trains a photo-reference character + renders a photo-effect clip
    c_resp = client.post(
        "/v1/characters",
        json={
            "name": "Tenant A Talent",
            "kind": "photo_reference",
            "consent_attestation": VALID_CONSENT,
        },
        headers=auth_a,
    )
    assert c_resp.status_code == 201, c_resp.text
    cid = c_resp.json()["id"]
    ref_resp = client.put(
        f"/v1/characters/{cid}/references",
        params={"filename": "headshot.png", "label": "front"},
        content=_make_sample_png(),
        headers=auth_a,
    )
    assert ref_resp.status_code == 200, ref_resp.text
    assert client.post(f"/v1/characters/{cid}/train", json={}, headers=auth_a).status_code == 200

    pe_resp = client.post(
        "/v1/photo-effects",
        json={"character_id": cid, "effect": "warm_glow", "duration_s": 2.5},
        headers=auth_a,
    )
    assert pe_resp.status_code == 201, pe_resp.text
    clip_id = pe_resp.json()["id"]

    # Listings for Tenant B are completely empty
    assert client.get("/v1/characters", headers=auth_b).json() == []
    assert client.get("/v1/photo-effects", headers=auth_b).json() == []

    # Every single resource route returns 404 to Tenant B
    svg_text = (RIGS_DIR / "bobbin" / "character.svg").read_text(encoding="utf-8")
    manifest = json.loads((RIGS_DIR / "bobbin" / "rig.json").read_text(encoding="utf-8"))
    checks = (
        client.get(f"/v1/characters/{cid}", headers=auth_b),
        client.patch(f"/v1/characters/{cid}", json={"name": "Hijack"}, headers=auth_b),
        client.delete(f"/v1/characters/{cid}", headers=auth_b),
        client.put(f"/v1/characters/{cid}/references", content=_make_sample_png(), headers=auth_b),
        client.put(f"/v1/characters/{cid}/rig", json={"svg_text": svg_text, "manifest": manifest}, headers=auth_b),
        client.post(f"/v1/characters/{cid}/train", json={}, headers=auth_b),
        client.get(f"/v1/characters/{cid}/pose-sheet", headers=auth_b),
        client.post("/v1/jobs", json={"topic": "Steal character", "character_id": cid}, headers=auth_b),
        client.post("/v1/photo-effects", json={"character_id": cid, "effect": "noir_push"}, headers=auth_b),
        client.get(f"/v1/photo-effects/{clip_id}", headers=auth_b),
        client.get(f"/v1/photo-effects/{clip_id}/files/output.mp4", headers=auth_b),
        client.get(f"/v1/photo-effects/{clip_id}/files/verify.json", headers=auth_b),
        client.delete(f"/v1/photo-effects/{clip_id}", headers=auth_b),
    )
    for resp in checks:
        assert resp.status_code == 404, f"expected 404, got {resp.status_code}: {resp.text}"

    # GraphQL parity + cross-tenant isolation
    gql_list_a = client.post(
        "/v1/graphql",
        json={"query": "{ characters { id name trainingStatus } photoEffects { id effect } }"},
        headers=auth_a,
    )
    assert gql_list_a.status_code == 200
    data_a = gql_list_a.json()["data"]
    assert data_a["characters"][0]["id"] == cid
    assert data_a["photoEffects"][0]["id"] == clip_id

    gql_cross_b = client.post(
        "/v1/graphql",
        json={"query": f'{{ character(id: "{cid}") {{ id name }} }}'},
        headers=auth_b,
    )
    assert gql_cross_b.status_code == 200
    assert gql_cross_b.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"

    # Tenant A can delete both cleanly; subsequent fetches return 404
    assert client.delete(f"/v1/photo-effects/{clip_id}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/photo-effects/{clip_id}", headers=auth_a).status_code == 404
    assert client.delete(f"/v1/characters/{cid}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/characters/{cid}", headers=auth_a).status_code == 404
