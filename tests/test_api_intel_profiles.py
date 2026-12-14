"""HTTP API integration tests for measured reference profiles, format profiles, and paid intel (VS-15-001)."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from video_studio import intel_service, jobs, reference_service
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, LlmCall, Upload, UploadStatus, session_scope
from video_studio.ingest import source_path
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

pytestmark = pytest.mark.db


def _make_segmented_mp4(dest: Path, segments: list[tuple[str, float]], *, fps: int = 10) -> Path:
    inputs: list[str] = []
    refs: list[str] = []
    for idx, (color, dur_s) in enumerate(segments):
        inputs.extend(["-f", "lavfi", "-i", f"color=c={color}:s=160x90:r={fps}:d={dur_s}"])
        refs.append(f"[{idx}:v]")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *inputs,
            "-filter_complex",
            f"{''.join(refs)}concat=n={len(segments)}:v=1:a=0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(fps * 20),
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return dest


def _seed_ready_video_upload(tenant_id: uuid.UUID, mp4_path: Path) -> uuid.UUID:
    settings = get_settings()
    upload_id = uuid.uuid4()
    dest = source_path(settings.data_dir, tenant_id, upload_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = mp4_path.read_bytes()
    dest.write_bytes(data)
    with session_scope() as db:
        db.add(
            Upload(
                id=upload_id,
                tenant_id=tenant_id,
                filename="reference.mp4",
                size_bytes=len(data),
                received_bytes=len(data),
                status=UploadStatus.READY,
                duration_ms=6000,
                width=160,
                height=90,
            )
        )
    return upload_id


def test_reference_profile_lifecycle_real_media_idempotency_and_tenant_isolation(
    client: TestClient, make_tenant, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_a, auth_a = make_tenant(f"prof-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"prof-b-{uuid.uuid4().hex[:8]}")

    mp4 = _make_segmented_mp4(tmp_path / "ref.mp4", [("black", 1.5), ("white", 2.0), ("black", 2.5)], fps=10)
    upload_id = _seed_ready_video_upload(uuid.UUID(tenant_a), mp4)

    # Tenant B cannot profile Tenant A's upload -> 404.
    cross_create = client.post(
        "/v1/intel/reference-profiles",
        headers=auth_b,
        json={"upload_id": str(upload_id)},
    )
    assert cross_create.status_code == 404

    body = {
        "upload_id": str(upload_id),
        "transcript": " ".join(["word"] * 18),
        "chapters": [
            {"start_time": 0.0, "end_time": 1.5, "title": "Ch 1"},
            {"start_time": 1.5, "end_time": 3.5, "title": "Ch 2"},
            {"start_time": 3.5, "end_time": 6.0, "title": "Ch 3"},
        ],
    }
    idem_headers = {**auth_a, "Idempotency-Key": f"prof-{uuid.uuid4().hex[:12]}"}
    created = client.post("/v1/intel/reference-profiles", headers=idem_headers, json=body)
    assert created.status_code == 202, created.text
    job = created.json()
    assert job["kind"] == reference_service.KIND
    assert job["status"] == "queued"

    # Idempotent replay returns same job; different payload with same key returns 409.
    replay = client.post("/v1/intel/reference-profiles", headers=idem_headers, json=body)
    assert replay.status_code == 202
    assert replay.json()["id"] == job["id"]

    conflict = client.post(
        "/v1/intel/reference-profiles",
        headers=idem_headers,
        json={"upload_id": str(upload_id), "transcript": "different transcript"},
    )
    assert conflict.status_code == 409

    # Run the real reference profiling worker job (real ffprobe + ffmpeg scene detection).
    final_status = jobs.execute(uuid.UUID(job["id"]), get_settings(), None, final_attempt=True)
    assert final_status == JobStatus.SUCCEEDED

    # Owner inspects measured profile and list.
    fetched = client.get(f"/v1/intel/reference-profiles/{job['id']}", headers=auth_a)
    assert fetched.status_code == 200, fetched.text
    payload = fetched.json()
    assert payload["id"] == job["id"]
    assert payload["provenance"] == REFERENCE_ANALYSIS_ONLY
    prof = payload["profile"]
    dt = 1.0 / prof["fps"]
    assert prof["width"] == 160 and prof["height"] == 90
    assert prof["duration_s"] == pytest.approx(6.0, abs=dt)
    assert len(prof["cut_times_s"]) == 2
    assert prof["cuts_per_min"] == pytest.approx(20.0, abs=0.5)
    assert prof["shot_lengths"]["median"] == pytest.approx(2.0, abs=dt)
    assert prof["word_count"] == 18
    assert prof["wpm"] == pytest.approx(180.0, abs=3.0)
    assert prof["chapter_count"] == 3

    listed = client.get("/v1/intel/reference-profiles", headers=auth_a)
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()] == [job["id"]]

    # Tenant isolation: Tenant B gets 404 on GET and DELETE, empty list on GET collection.
    assert client.get(f"/v1/intel/reference-profiles/{job['id']}", headers=auth_b).status_code == 404
    assert client.delete(f"/v1/intel/reference-profiles/{job['id']}", headers=auth_b).status_code == 404
    assert client.get("/v1/intel/reference-profiles", headers=auth_b).json() == []

    # Owner delete purges profile and subsequent GET returns 404.
    assert client.delete(f"/v1/intel/reference-profiles/{job['id']}", headers=auth_a).status_code == 204
    assert client.get(f"/v1/intel/reference-profiles/{job['id']}", headers=auth_a).status_code == 404
    with session_scope() as db:
        row = db.get(Job, uuid.UUID(job["id"]))
        assert row is not None and row.purged_at is not None


def test_platform_url_disabled_returns_422_and_bad_payload_rejected(client: TestClient, make_tenant) -> None:
    _, auth = make_tenant(f"prof-422-{uuid.uuid4().hex[:8]}")
    resp = client.post(
        "/v1/intel/reference-profiles",
        headers=auth,
        json={"media_url": "https://www.youtube.com/watch?v=1ps0SOVIX5M"},
    )
    assert resp.status_code == 422
    assert "Platform page downloads are unavailable" in resp.text

    # Must provide exactly one of upload_id or media_url.
    both = client.post("/v1/intel/reference-profiles", headers=auth, json={})
    assert both.status_code == 422


def test_format_profiles_budgeted_and_tenant_isolated(client: TestClient, make_tenant, monkeypatch) -> None:
    _, auth_a = make_tenant(f"fmt-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"fmt-b-{uuid.uuid4().hex[:8]}")

    # Off by default -> 503.
    off = client.post("/v1/intel/format-profiles", headers=auth_a, json={"transcript": "hello world"})
    assert off.status_code == 503

    monkeypatch.setenv("VS_AGENT_ENABLED", "true")
    monkeypatch.setenv("VS_ANTHROPIC_API_KEY", "sk-ant-test-only")
    get_settings.cache_clear()

    valid_format = {
        "hook_pattern": "Direct curiosity question in first 5 seconds",
        "section_beats": [
            {"beat": "Cold open hook", "runtime_pct": 15.0},
            {"beat": "Core explanation with visual examples", "runtime_pct": 70.0},
            {"beat": "Takeaway and closing loop", "runtime_pct": 15.0},
        ],
        "retention_devices": ["Open loop", "Pattern interrupt"],
        "tone_voice_notes": "Calm analytical narrator",
        "cta": "Subscribe for weekly breakdowns",
        "wpm_target": 182.0,
        "visual_recipe": {
            "palette_hexes": ["#F4F1EA", "#1D2A3A"],
            "character_description": None,
            "scene_types": ["diagram", "closeup"],
            "on_screen_text_density": "medium",
        },
    }

    class FakeClient:
        pass

    def fake_call_model(settings, client_obj, entry_id, system, tool_defs, messages, timeout, **kw):
        return SimpleNamespace(
            id="msg_test_1",
            model=settings.agent_priced_id,
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=json.dumps(valid_format))],
            usage=SimpleNamespace(
                input_tokens=120,
                output_tokens=90,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
        )

    from video_studio.agent import runner

    monkeypatch.setattr(runner, "build_client", lambda s: FakeClient())
    monkeypatch.setattr(runner, "call_model", fake_call_model)

    created = client.post(
        "/v1/intel/format-profiles",
        headers=auth_a,
        json={"transcript": "In 1970 a quiet experiment revealed how minds see themselves."},
    )
    assert created.status_code == 201, created.text
    fmt = created.json()
    assert fmt["provenance"] == REFERENCE_ANALYSIS_ONLY
    assert fmt["profile"]["hook_pattern"] == valid_format["hook_pattern"]

    # Owner lists and gets; Tenant B gets 404 and empty list.
    assert [row["id"] for row in client.get("/v1/intel/format-profiles", headers=auth_a).json()] == [fmt["id"]]
    assert client.get(f"/v1/intel/format-profiles/{fmt['id']}", headers=auth_a).status_code == 200
    assert client.get(f"/v1/intel/format-profiles/{fmt['id']}", headers=auth_b).status_code == 404
    assert client.get("/v1/intel/format-profiles", headers=auth_b).json() == []


def test_paid_topic_demand_and_niche_503_when_off_and_budgeted_when_enabled(
    client: TestClient, make_tenant, monkeypatch
) -> None:
    tenant_id, auth = make_tenant(f"paid-intel-{uuid.uuid4().hex[:8]}")

    assert client.post("/v1/intel/topic-demand", headers=auth, json={"topics": ["joinery"]}).status_code == 503
    assert client.post("/v1/intel/niche", headers=auth, json={"niche": "woodworking"}).status_code == 503

    monkeypatch.setenv("VS_INTEL_PROVIDER", "http")
    monkeypatch.setenv("VS_INTEL_API_BASE_URL", "https://intel.example.test")
    monkeypatch.setenv("VS_INTEL_API_KEY", "secret-intel-key")
    get_settings.cache_clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/trend":
            return httpx.Response(
                200,
                json={
                    "series": [{"value": 40}, {"value": 60}, {"value": 80}],
                    "granularity": "weekly",
                },
            )
        if request.url.path == "/v1/suggest":
            return httpx.Response(200, json={"suggestions": ["hand tool joinery guide", "woodworking bench basics"]})
        return httpx.Response(404)

    monkeypatch.setattr(intel_service, "_paid_transport", httpx.MockTransport(handler))

    demand = client.post("/v1/intel/topic-demand", headers=auth, json={"topics": ["joinery"]})
    assert demand.status_code == 200, demand.text
    rows = demand.json()
    assert len(rows) == 1 and rows[0]["topic"] == "joinery" and rows[0]["demand"] > 0

    niche = client.post("/v1/intel/niche", headers=auth, json={"niche": "woodworking", "seeds": ["joinery"]})
    assert niche.status_code == 200, niche.text
    assert len(niche.json()) >= 1

    # Paid intel calls were recorded in llm_calls under kind="intel" for this tenant only.
    with session_scope() as db:
        calls = list(db.scalars(select(LlmCall).where(LlmCall.tenant_id == uuid.UUID(tenant_id))))
    assert len(calls) == 3  # 1 topic + 2 unique niche/seed queries
    assert all(c.kind == "intel" for c in calls)
