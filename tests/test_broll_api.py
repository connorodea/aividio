"""API, worker, GraphQL, MCP, and tenant-isolation integration tests for VS-08-003 Auto B-roll."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from video_studio import asset_library, ingest
from video_studio.config import get_settings
from video_studio.db import JobStatus, Upload, UploadStatus, session_scope, utcnow
from video_studio.jobs import execute as execute_job
from video_studio.storage import job_dir
from video_studio.timeline import Timeline

pytestmark = pytest.mark.db
needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)


@pytest.fixture(autouse=True)
def _no_enqueue(monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _job_id: None)


def _synth_video(
    out_path: Path,
    *,
    hex_color: str,
    duration_s: float,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    with_audio: bool = True,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={hex_color}:s={width}x{height}:r={fps}:d={duration_s:.3f}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={duration_s:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
        ]
    else:
        cmd += [
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
        ]
    cmd += ["-f", "mp4", str(out_path)]
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
    return out_path


def _create_upload_row(
    tenant_id: uuid.UUID | str,
    *,
    filename: str = "talking_head.mp4",
    status: UploadStatus = UploadStatus.READY,
    duration_ms: int = 9000,
    hex_color: str | None = None,
    with_audio: bool = True,
) -> uuid.UUID:
    settings = get_settings()
    tid = uuid.UUID(str(tenant_id))
    uid = uuid.uuid4()
    src = ingest.source_path(settings.data_dir, tid, uid)
    is_vid = ingest.upload_kind(filename) == "video"
    if hex_color is not None:
        _synth_video(src, hex_color=hex_color, duration_s=duration_ms / 1000.0, with_audio=with_audio)
        size = src.stat().st_size
        sha = hashlib.sha256(src.read_bytes()).hexdigest()
    else:
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"placeholder")
        size = 11
        sha = hashlib.sha256(b"placeholder").hexdigest()
    with session_scope() as db:
        db.add(
            Upload(
                id=uid,
                tenant_id=tid,
                filename=filename,
                content_type="video/mp4" if is_vid else "audio/wav",
                size_bytes=size,
                received_bytes=size,
                status=status,
                container="mov" if is_vid else "wav",
                duration_ms=duration_ms,
                width=1080 if is_vid else None,
                height=1920 if is_vid else None,
                has_audio=with_audio,
                sha256=sha,
                completed_at=utcnow() if status == UploadStatus.READY else None,
            )
        )
    return uid


def _sample_words() -> list[dict]:
    tokens = [
        "Today",
        "we",
        "explore",
        "alpine",
        "mountains",
        "bright",
        "oceans",
        "fresh",
        "coffee",
        "roasting",
        "across",
        "coastal",
        "valleys",
        "before",
        "sunset",
        "arrives",
        "over",
        "harbors",
    ]
    return [{"text": t, "start_ms": 200 + i * 450, "end_ms": 200 + i * 450 + 400} for i, t in enumerate(tokens)]


def test_broll_layouts_and_plan_positive_and_negative(client, make_tenant):
    tid_a, auth_a = make_tenant(f"broll-a-{uuid.uuid4().hex[:6]}")
    _, auth_b = make_tenant(f"broll-b-{uuid.uuid4().hex[:6]}")

    # Layouts catalog returns canonical layouts + user-facing aliases (cover, split_50_50, pip).
    r = client.get("/v1/broll/layouts", headers=auth_a)
    assert r.status_code == 200, r.text
    layouts = {row["id"]: row for row in r.json()}
    assert "cover" in layouts["full"]["aliases"]
    assert "split_50_50" in layouts["split-50"]["aliases"]
    assert "pip" in layouts["pip-br"]["aliases"]

    upload_a = _create_upload_row(tid_a, duration_ms=10_000)

    # Frequency 0 -> 0 auto inserts.
    zero = client.post(
        "/v1/broll/plan",
        json={"upload_id": str(upload_a), "frequency": 0, "words": _sample_words()},
        headers=auth_a,
    )
    assert zero.status_code == 200, zero.text
    assert zero.json()["insert_count"] == 0 and zero.json()["coverage_pct"] == 0.0

    # Higher frequency + layout_cycle across cover, split_50_50, pip.
    planned = client.post(
        "/v1/broll/plan",
        json={
            "upload_id": str(upload_a),
            "frequency": 70,
            "default_layout": "cover",
            "layout_cycle": ["cover", "split_50_50", "pip"],
            "words": _sample_words(),
        },
        headers=auth_a,
    )
    assert planned.status_code == 200, planned.text
    data = planned.json()
    assert data["insert_count"] >= 2
    assert data["coverage_ms"] > 0
    assert {item["layout"] for item in data["planned"]} <= {"full", "split-50", "pip-br"}

    # Negative: frequency > 100 -> 422.
    bad_freq = client.post(
        "/v1/broll/plan",
        json={"upload_id": str(upload_a), "frequency": 101},
        headers=auth_a,
    )
    assert bad_freq.status_code == 422

    # Negative: unknown layout never echoes caller marker -> 422.
    marker = "BROLL-BAD-MARKER-99"
    bad_layout = client.post(
        "/v1/broll/plan",
        json={"upload_id": str(upload_a), "frequency": 40, "default_layout": marker},
        headers=auth_a,
    )
    assert bad_layout.status_code == 422
    assert marker not in bad_layout.text

    # Negative: overlapping manual inserts -> 422.
    overlap = client.post(
        "/v1/broll/plan",
        json={
            "upload_id": str(upload_a),
            "frequency": 0,
            "manual_inserts": [
                {"start_ms": 1000, "end_ms": 3000, "query": "ocean", "layout": "cover"},
                {"start_ms": 2500, "end_ms": 4500, "query": "coffee", "layout": "pip"},
            ],
        },
        headers=auth_a,
    )
    assert overlap.status_code == 422

    # Negative: non-video upload -> 422; pending upload -> 409.
    audio_u = _create_upload_row(tid_a, filename="voice.wav", duration_ms=5000)
    assert client.post("/v1/broll/plan", json={"upload_id": str(audio_u)}, headers=auth_a).status_code == 422

    pending_u = _create_upload_row(tid_a, status=UploadStatus.PENDING, duration_ms=5000)
    assert client.post("/v1/broll/plan", json={"upload_id": str(pending_u)}, headers=auth_a).status_code == 409

    # Strict tenant isolation: tenant B gets 404 (never 403) on tenant A's upload and asset_upload_id.
    iso = client.post("/v1/broll/plan", json={"upload_id": str(upload_a)}, headers=auth_b)
    assert iso.status_code == 404

    tid_b = uuid.UUID(client.get("/v1/account", headers=auth_b).json()["tenant_id"])
    upload_b = _create_upload_row(tid_b, duration_ms=10_000)
    iso_asset = client.post(
        "/v1/broll/plan",
        json={
            "upload_id": str(upload_b),
            "frequency": 0,
            "manual_inserts": [
                {
                    "start_ms": 1000,
                    "end_ms": 3000,
                    "query": "stolen",
                    "layout": "cover",
                    "asset_upload_id": str(upload_a),
                }
            ],
        },
        headers=auth_b,
    )
    assert iso_asset.status_code == 404


def test_broll_job_creation_idempotency_and_tenant_isolation(client, make_tenant):
    tid_a, auth_a = make_tenant(f"broll-job-a-{uuid.uuid4().hex[:6]}")
    _, auth_b = make_tenant(f"broll-job-b-{uuid.uuid4().hex[:6]}")
    upload_a = _create_upload_row(tid_a, duration_ms=9000)

    payload = {
        "upload_id": str(upload_a),
        "frequency": 40,
        "default_layout": "cover",
        "layout_cycle": ["cover", "split_50_50", "pip"],
        "words": _sample_words(),
    }
    first = client.post("/v1/broll/jobs", json=payload, headers={**auth_a, "Idempotency-Key": "broll-k1"})
    assert first.status_code == 202, first.text
    job_id = first.json()["id"]
    assert first.json()["kind"] == "broll_compose"

    # Idempotent replay returns same job.
    replay = client.post("/v1/broll/jobs", json=payload, headers={**auth_a, "Idempotency-Key": "broll-k1"})
    assert replay.status_code == 202 and replay.json()["id"] == job_id

    # Idempotency conflict on changed frequency -> 409.
    conflict = client.post(
        "/v1/broll/jobs",
        json={**payload, "frequency": 80},
        headers={**auth_a, "Idempotency-Key": "broll-k1"},
    )
    assert conflict.status_code == 409

    # Manifest before completion -> 409 for owner, 404 for another tenant.
    assert client.get(f"/v1/broll/jobs/{job_id}/manifest", headers=auth_a).status_code == 409
    assert client.get(f"/v1/broll/jobs/{job_id}/manifest", headers=auth_b).status_code == 404

    # Another tenant cannot create a job from tenant A's upload -> 404.
    assert client.post("/v1/broll/jobs", json=payload, headers=auth_b).status_code == 404

    # Unauthenticated requests -> 401.
    assert client.get("/v1/broll/layouts").status_code == 401
    assert client.post("/v1/broll/plan", json={"upload_id": str(upload_a)}).status_code == 401
    assert client.post("/v1/broll/jobs", json=payload).status_code == 401
    assert client.get(f"/v1/broll/jobs/{job_id}/manifest").status_code == 401


@needs_ffmpeg
def test_broll_job_end_to_end_multi_layout_provenance_and_graphql(client, make_tenant):
    tid_a, auth_a = make_tenant(f"broll-e2e-a-{uuid.uuid4().hex[:6]}")
    _, auth_b = make_tenant(f"broll-e2e-b-{uuid.uuid4().hex[:6]}")
    settings = get_settings()

    # 1. Create real talking-head upload (9s 1080x1920 navy + 440Hz audio) and an explicit B-roll clip upload (emerald).
    base_upload = _create_upload_row(
        tid_a, filename="creator_talk.mp4", duration_ms=9000, hex_color="0x102040", with_audio=True
    )
    clip_upload = _create_upload_row(
        tid_a, filename="emerald_cutaway.mp4", duration_ms=3000, hex_color="0x00A86B", with_audio=False
    )

    # 2. Add a tagged clip to tenant A's B-roll asset library (amber).
    tid_a_uuid = uuid.UUID(str(tid_a))
    lib_dir = asset_library.library_dir(settings.data_dir, tid_a_uuid)
    amber_tmp = settings.data_dir / f"amber_{uuid.uuid4().hex[:6]}.mp4"
    _synth_video(amber_tmp, hex_color="0xFFBF00", duration_s=3.0, with_audio=False)
    asset_library.add_clip(
        lib_dir,
        "ocean_waves.mp4",
        amber_tmp.read_bytes(),
        tags=["ocean", "waves"],
        license="CC0",
        author="Ocean Studio",
    )
    amber_tmp.unlink(missing_ok=True)

    # 3. Queue B-roll job mixing cover (explicit upload), split 50/50 (tenant library), and PiP (procedural fallback).
    words = [
        {"text": "Hello", "start_ms": 200, "end_ms": 600},
        {"text": "world", "start_ms": 650, "end_ms": 1100},
        {"text": "check", "start_ms": 1200, "end_ms": 1600},
        {"text": "this", "start_ms": 1650, "end_ms": 2000},
        {"text": "ocean", "start_ms": 4600, "end_ms": 5200},
        {"text": "coffee", "start_ms": 7000, "end_ms": 7600},
    ]
    create_resp = client.post(
        "/v1/broll/jobs",
        json={
            "upload_id": str(base_upload),
            "frequency": 0,
            "default_layout": "cover",
            "words": words,
            "burn_captions": True,
            "enable_procedural_fallback": True,
            "manual_inserts": [
                {
                    "start_ms": 1800,
                    "end_ms": 3400,
                    "query": "emerald",
                    "layout": "cover",
                    "asset_upload_id": str(clip_upload),
                },
                {
                    "start_ms": 4500,
                    "end_ms": 6100,
                    "query": "ocean",
                    "layout": "split_50_50",
                },
                {
                    "start_ms": 7000,
                    "end_ms": 8400,
                    "query": "espresso",
                    "layout": "pip",
                },
            ],
        },
        headers=auth_a,
    )
    assert create_resp.status_code == 202, create_resp.text
    job_id = uuid.UUID(create_resp.json()["id"])

    # 4. Run the real job executor (produces output.mp4, timeline.json, captions.srt, broll_manifest.json).
    final_status = execute_job(job_id, settings, providers=None, final_attempt=True)
    assert final_status == JobStatus.SUCCEEDED

    # 5. Verify REST manifest and timeline.json provenance for EVERY inserted asset.
    manifest_resp = client.get(f"/v1/broll/jobs/{job_id}/manifest", headers=auth_a)
    assert manifest_resp.status_code == 200, manifest_resp.text
    manifest = manifest_resp.json()
    assert manifest["insert_count"] == 3
    assert [ins["layout"] for ins in manifest["inserts"]] == ["full", "split-50", "pip-br"]
    assert [ins["provenance"]["source"] for ins in manifest["inserts"]] == [
        "upload",
        "tenant-library",
        "procedural-broll",
    ]
    assert manifest["inserts"][0]["provenance"]["upload_id"] == str(clip_upload)
    assert all(len(ins["sha256"]) == 64 for ins in manifest["inserts"])

    # Verify canonical timeline.json contains every inserted asset with full provenance.
    jdir = job_dir(settings.data_dir, tid_a_uuid, job_id)
    tl = Timeline.model_validate_json((jdir / "timeline.json").read_text(encoding="utf-8"))
    tl_assets = {a.id: a for a in tl.assets}
    for ins in manifest["inserts"]:
        asset = tl_assets[ins["asset_id"]]
        assert asset.sha256 == ins["sha256"]
        assert asset.provenance.source == ins["provenance"]["source"]
        assert asset.provenance.license == ins["provenance"]["license"]
    assert (jdir / "output.mp4").is_file()
    assert (jdir / "captions.srt").is_file()

    # Verify /v1/jobs/{id}/files includes output.mp4, captions.srt, timeline.json, broll_manifest.json.
    files_resp = client.get(f"/v1/jobs/{job_id}/files", headers=auth_a)
    assert files_resp.status_code == 200, files_resp.text
    file_names = set(files_resp.json()["files"])
    assert {"output.mp4", "captions.srt", "timeline.json", "broll_manifest.json"} <= file_names

    # Verify GraphQL parity (brollLayouts + brollManifest) and cross-tenant 404 isolation.
    gql_ok = client.post(
        "/v1/graphql",
        json={
            "query": """
                query($jobId: UUID!) {
                    brollLayouts { id aliases description }
                    brollManifest(jobId: $jobId) {
                        jobId
                        insertCount
                        inserts { assetId layout provenance { source license uploadId } }
                    }
                }
            """,
            "variables": {"jobId": str(job_id)},
        },
        headers=auth_a,
    )
    assert gql_ok.status_code == 200, gql_ok.text
    gql_data = gql_ok.json()["data"]
    assert len(gql_data["brollLayouts"]) == 6
    assert gql_data["brollManifest"]["insertCount"] == 3
    assert [i["layout"] for i in gql_data["brollManifest"]["inserts"]] == ["full", "split-50", "pip-br"]

    gql_other = client.post(
        "/v1/graphql",
        json={
            "query": "query($jobId: UUID!) { brollManifest(jobId: $jobId) { jobId } }",
            "variables": {"jobId": str(job_id)},
        },
        headers=auth_b,
    )
    assert gql_other.status_code == 200
    assert gql_other.json()["errors"][0]["extensions"]["status"] == 404

    # Cross-tenant REST manifest & files -> 404.
    assert client.get(f"/v1/broll/jobs/{job_id}/manifest", headers=auth_b).status_code == 404
    assert client.get(f"/v1/jobs/{job_id}/files", headers=auth_b).status_code == 404
