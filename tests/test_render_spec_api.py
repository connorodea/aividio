"""Unit, HTTP API, tenant-isolation, and Client tests for declarative RenderSpec v1."""

from __future__ import annotations

import inspect
import io
import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from video_studio.api import JobOut, app, current_tenant
from video_studio.client import Client, ClientConfig
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, Tenant, Upload, get_session
from video_studio.quotas import Usage
from video_studio.render_spec import (
    RenderSpec,
    build_combined_motion_spec,
    estimate_render_spec,
    render_spec_json_schema,
    validate_spec_payload,
)
from video_studio.render_spec_job import render_spec_sync
from video_studio.storage import job_dir
from video_studio.usage import RESERVED_RENDER_MS, TIMELINE_RENDER_KIND


def _valid_spec(*, duration_ms: int = 3000, width: int = 1080, height: int = 1920) -> dict:
    half = duration_ms // 2
    return {
        "schema_version": "1",
        "name": "Agent demo render",
        "seed": 42,
        "output": {"width": width, "height": height, "fps": 30, "format": "mp4", "background": "#101820"},
        "tracks": [
            {
                "id": "visuals",
                "kind": "video",
                "clips": [
                    {
                        "id": "scene1",
                        "kind": "image",
                        "solid_color": "#112233",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": half,
                        "motion": "zoom_in",
                    },
                    {
                        "id": "scene2",
                        "kind": "image",
                        "solid_color": "#334455",
                        "start_ms": half,
                        "in_ms": 0,
                        "out_ms": duration_ms - half,
                        "motion": "none",
                    },
                ],
            },
            {
                "id": "audio_main",
                "kind": "audio",
                "clips": [
                    {
                        "kind": "audio",
                        "tone_hz": 440.0,
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": duration_ms,
                        "gain_db": -6.0,
                    }
                ],
            },
            {
                "id": "captions_main",
                "kind": "caption",
                "clips": [
                    {
                        "kind": "caption",
                        "text": "Hello from declarative render v1",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": duration_ms,
                    }
                ],
            },
            {
                "id": "titles",
                "kind": "text",
                "clips": [
                    {
                        "kind": "text",
                        "role": "text",
                        "text": "Title Card",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": half,
                    }
                ],
            },
        ],
        "transitions": [{"at_ms": half, "name": "fade", "duration_ms": 400}],
    }


class _FakeDB:
    """Minimal in-memory SQLAlchemy-like session for unit-testing render_spec_api without Postgres."""

    def __init__(
        self,
        *,
        tenants: dict[uuid.UUID, Tenant] | None = None,
        uploads: list[Upload] | None = None,
        jobs: list[Job] | None = None,
    ) -> None:
        self.tenants = tenants or {}
        self.uploads = uploads or []
        self.jobs = jobs or []

    def get(self, model, pk):
        if model is Tenant:
            return self.tenants.get(pk)
        if model is Job:
            return next((j for j in self.jobs if j.id == pk), None)
        return None

    def get_one(self, model, pk):
        obj = self.get(model, pk)
        if obj is None:
            raise LookupError(f"{model.__name__} {pk} not found")
        return obj

    def scalars(self, stmt):
        sql = str(stmt)
        if "uploads" in sql:
            return SimpleNamespace(all=lambda: list(self.uploads))
        return SimpleNamespace(all=lambda: [])

    def scalar(self, stmt):
        sql = str(stmt)
        if "jobs" in sql:
            params = stmt.compile().params
            job_id = params.get("id_1")
            tenant_id = params.get("tenant_id_1")
            kind = params.get("kind_1")
            idem = params.get("idempotency_key_1")
            for j in self.jobs:
                if tenant_id is not None and j.tenant_id != tenant_id:
                    continue
                if job_id is not None and j.id != job_id:
                    continue
                if kind is not None and j.kind != kind:
                    continue
                if idem is not None and j.idempotency_key != idem:
                    continue
                return j
        return None

    def expire_all(self) -> None:
        pass


def _make_tenant_obj(plan: str = "pro") -> Tenant:
    return Tenant(
        id=uuid.uuid4(),
        name="acme",
        plan=plan,
        created_at=datetime(2026, 1, 15, tzinfo=UTC),
    )


def _make_job_obj(
    tenant_id: uuid.UUID,
    spec: dict,
    *,
    job_status: JobStatus = JobStatus.QUEUED,
    idempotency_key: str | None = None,
    result: dict | None = None,
    kind: str = TIMELINE_RENDER_KIND,
) -> Job:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    return Job(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        topic=spec.get("name") or "Declarative timeline render",
        template="bold",
        kind=kind,
        status=job_status,
        stage="render" if job_status == JobStatus.RUNNING else None,
        progress=1.0 if job_status == JobStatus.SUCCEEDED else 0.0,
        detail="done" if job_status == JobStatus.SUCCEEDED else None,
        attempts=1 if job_status != JobStatus.QUEUED else 0,
        error="boom" if job_status == JobStatus.FAILED else None,
        options={"spec": spec, RESERVED_RENDER_MS: 3000},
        result=result,
        idempotency_key=idempotency_key,
        created_at=now,
        started_at=now if job_status != JobStatus.QUEUED else None,
        finished_at=now if job_status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED) else None,
    )


# ---------- Schema & Validation unit tests ----------


def test_published_json_schema_has_v1_contract():
    schema = render_spec_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["schema_version"] == "1"
    props = schema["properties"]
    assert {"schema_version", "output", "tracks", "transitions", "seed"} <= set(props)


def test_validate_collects_multiple_structural_errors_with_json_pointers():
    bad = {
        "schema_version": "1",
        "output": {"width": 1081, "height": 100, "fps": 120, "format": "avi"},
        "tracks": [
            {
                "id": "v1",
                "kind": "video",
                "clips": [
                    {
                        "kind": "image",
                        "solid_color": "not-a-color",
                        "start_ms": -5,
                        "in_ms": 2000,
                        "out_ms": 1000,
                    }
                ],
            }
        ],
    }
    spec, result = validate_spec_payload(bad)
    assert spec is None
    assert result.valid is False
    pointers = {e.pointer for e in result.errors}
    assert "/output/width" in pointers
    assert "/output/height" in pointers
    assert "/output/fps" in pointers
    assert "/output/format" in pointers
    assert "/tracks/0/clips/0/start_ms" in pointers
    assert "/tracks/0/clips/0/solid_color" in pointers
    assert len(result.errors) >= 6


def test_render_spec_accepts_every_catalogue_caption_style():
    from video_studio.caption_styles import catalog

    for row in catalog():
        _, result = validate_spec_payload({**_valid_spec(), "caption_preset": {"style": row["id"]}})
        assert result.valid, (row["id"], result.errors)


def test_validate_collects_all_semantic_errors_with_json_pointers():
    bad = {
        "schema_version": "1",
        "duration_ms": 2000,
        "caption_preset": {"style": "nonexistent-style"},
        "tracks": [
            {
                "id": "t1",
                "kind": "video",
                "clips": [
                    {"id": "c1", "kind": "image", "solid_color": "#111111", "start_ms": 0, "in_ms": 0, "out_ms": 1500},
                    {
                        "id": "c1",
                        "kind": "image",
                        "solid_color": "#222222",
                        "start_ms": 1000,
                        "in_ms": 0,
                        "out_ms": 1500,
                    },
                ],
            },
            {
                "id": "t1",
                "kind": "audio",
                "clips": [
                    {"kind": "caption", "text": "wrong kind", "start_ms": 0, "in_ms": 0, "out_ms": 1000},
                ],
            },
        ],
        "transitions": [
            {"at_ms": 2000, "name": "fade", "duration_ms": 300},
            {"at_ms": 2000, "name": "dissolve", "duration_ms": 300},
        ],
    }
    spec, result = validate_spec_payload(bad)
    assert spec is not None
    assert result.valid is False
    pairs = {(e.code, e.pointer) for e in result.errors}
    assert ("unknown_caption_style", "/caption_preset/style") in pairs
    assert ("duplicate_track_id", "/tracks/1/id") in pairs
    assert ("duplicate_clip_id", "/tracks/0/clips/1/id") in pairs
    assert ("overlapping_visual_clips", "/tracks/0/clips/1/start_ms") in pairs
    assert ("clip_exceeds_duration", "/tracks/0/clips/1/start_ms") in pairs
    assert ("incompatible_clip_kind", "/tracks/1/clips/0/kind") in pairs
    assert ("transition_out_of_bounds", "/transitions/0/at_ms") in pairs
    assert ("transition_out_of_bounds", "/transitions/1/at_ms") in pairs
    assert ("duplicate_transition", "/transitions/1/at_ms") in pairs


def test_validate_unsupported_schema_version():
    _, result = validate_spec_payload({"schema_version": "99", "tracks": []})
    assert not result.valid
    assert result.errors[0].pointer == "/schema_version"
    assert result.errors[0].code == "unsupported_schema_version"


def test_validate_motion_clip_adapts_creative_spec_rules():
    good_motion = {
        "schema_version": "1",
        "output": {"width": 1080, "height": 1920, "fps": 30, "format": "mp4"},
        "tracks": [
            {
                "id": "motion_overlay",
                "kind": "motion",
                "clips": [
                    {
                        "kind": "motion",
                        "start_ms": 500,
                        "in_ms": 0,
                        "out_ms": 2000,
                        "background": "#00000000",
                        "variables": {"headline": "Live Stats"},
                        "layers": [
                            {
                                "kind": "rectangle",
                                "id": "badge",
                                "start_frame": 0,
                                "end_frame": 45,
                                "width": 400,
                                "height": 120,
                                "color": "#FF3366",
                                "keyframes": [
                                    {"frame": 0, "x": 40, "y": 80, "opacity": 0.0},
                                    {"frame": 15, "x": 40, "y": 80, "opacity": 1.0, "easing": "ease_out"},
                                ],
                            },
                            {
                                "kind": "text",
                                "id": "headline_txt",
                                "start_frame": 0,
                                "end_frame": 45,
                                "width": 360,
                                "height": 80,
                                "variable": "headline",
                                "color": "#FFFFFF",
                                "font_size": 42,
                            },
                        ],
                    }
                ],
            }
        ],
    }
    spec, res = validate_spec_payload(good_motion)
    assert res.valid, res.errors
    assert spec is not None
    creative, vars_map = build_combined_motion_spec(spec, [spec.tracks[0].clips[0]])
    assert creative.frame_count == 75  # 500ms start + 2000ms duration = 2500ms @ 30fps
    assert creative.layers[0].start_frame == 15  # shifted by 500 ms @ 30fps
    assert vars_map == {"m0_headline": "Live Stats"}

    # Missing variable fails validation with exact JSON pointer.
    bad_motion = {**good_motion}
    bad_motion["tracks"] = [
        {**good_motion["tracks"][0], "clips": [{**good_motion["tracks"][0]["clips"][0], "variables": {}}]}
    ]
    _, bad_res = validate_spec_payload(bad_motion)
    assert not bad_res.valid
    assert any(
        e.pointer == "/tracks/0/clips/0/variables" and e.code == "motion_variables_mismatch" for e in bad_res.errors
    )


# ---------- Estimate tests (dynamic pricing, never fixed numbers) ----------


def test_estimate_computes_dynamic_provider_cost_and_unknown_pricing(monkeypatch):
    tenant = _make_tenant_obj("pro")
    db = _FakeDB(tenants={tenant.id: tenant})
    monkeypatch.setattr(
        "video_studio.render_spec.current_usage",
        lambda *_a, **_kw: Usage(period_start=datetime(2026, 12, 1, tzinfo=UTC).date(), render_seconds_used=12),
    )

    # 1. Local-only spec -> $0.00 provider cost, exact duration & quota math.
    local_spec = RenderSpec.model_validate(_valid_spec(duration_ms=4500))
    est_local = estimate_render_spec(local_spec, db=db, tenant_id=tenant.id, settings=Settings())
    assert est_local.duration_ms == 4500
    assert est_local.frame_count == 135
    assert est_local.quota.quota_seconds == 5
    assert est_local.quota.render_seconds_used == 12
    assert est_local.quota.fits_quota is True
    assert est_local.provider_cost_usd == 0.0
    assert est_local.provider_cost_reason is None

    # 2. Replicate image + video spec -> reflects Settings dynamically (never fixed constants).
    rep_spec_raw = {
        "schema_version": "1",
        "output": {"width": 1080, "height": 1920, "fps": 30, "format": "mp4"},
        "tracks": [
            {
                "id": "v",
                "kind": "video",
                "clips": [
                    {"kind": "image", "provider": {"name": "replicate"}, "start_ms": 0, "in_ms": 0, "out_ms": 2000},
                    {"kind": "image", "provider": {"name": "replicate"}, "start_ms": 2000, "in_ms": 0, "out_ms": 2000},
                    {"kind": "video", "provider": {"name": "replicate"}, "start_ms": 4000, "in_ms": 0, "out_ms": 2000},
                ],
            }
        ],
    }
    rep_spec = RenderSpec.model_validate(rep_spec_raw)
    s1 = Settings(replicate_image_price_usd=0.004, replicate_video_price_usd=0.07)
    s2 = Settings(replicate_image_price_usd=0.010, replicate_video_price_usd=0.12)
    est1 = estimate_render_spec(rep_spec, db=db, tenant_id=tenant.id, settings=s1)
    est2 = estimate_render_spec(rep_spec, db=db, tenant_id=tenant.id, settings=s2)
    assert est1.provider_cost_usd == pytest.approx(0.078)
    assert est2.provider_cost_usd == pytest.approx(0.140)
    assert est1.provider_cost_usd != est2.provider_cost_usd

    # 3. Unknown pricing provider (fal / deepgram) -> null with explicit reason.
    unknown_spec = RenderSpec.model_validate(
        {
            "schema_version": "1",
            "tracks": [
                {
                    "id": "v",
                    "kind": "video",
                    "clips": [
                        {"kind": "video", "provider": {"name": "fal"}, "start_ms": 0, "in_ms": 0, "out_ms": 2000}
                    ],
                },
                {
                    "id": "a",
                    "kind": "audio",
                    "clips": [
                        {"kind": "audio", "provider": {"name": "deepgram"}, "start_ms": 0, "in_ms": 0, "out_ms": 2000}
                    ],
                },
            ],
        }
    )
    est_unknown = estimate_render_spec(unknown_spec, db=db, tenant_id=tenant.id, settings=Settings())
    assert est_unknown.provider_cost_usd is None
    assert est_unknown.provider_cost_reason is not None
    assert "fal" in est_unknown.provider_cost_reason
    assert "deepgram" in est_unknown.provider_cost_reason


# ---------- HTTP API tests (FastAPI TestClient with dependency overrides) ----------


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    owner = _make_tenant_obj("pro")
    other = _make_tenant_obj("pro")
    db = _FakeDB(tenants={owner.id: owner, other.id: other})
    current = {"tenant_id": owner.id}

    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()

    def _override_tenant():
        return current["tenant_id"]

    def _override_db():
        yield db

    app.dependency_overrides[current_tenant] = _override_tenant
    app.dependency_overrides[get_session] = _override_db
    monkeypatch.setattr(
        "video_studio.render_spec.current_usage",
        lambda *_a, **_kw: Usage(period_start=datetime(2026, 12, 1, tzinfo=UTC).date(), render_seconds_used=0),
    )

    def fake_queue(session, tenant_id, kind, topic, options, idempotency_key=None, *, reserved_render_ms=0, **_kw):
        # Honor idempotency replay / conflict in fake queue too.
        if idempotency_key:
            for existing in db.jobs:
                if existing.tenant_id == tenant_id and existing.idempotency_key == idempotency_key:
                    orig = dict(existing.options or {})
                    orig.pop(RESERVED_RENDER_MS, None)
                    if existing.kind != kind or orig != options:
                        from fastapi import HTTPException

                        raise HTTPException(409, "idempotency key reused with a different request")
                    return JobOut.model_validate(existing, from_attributes=True)
        job = _make_job_obj(
            tenant_id,
            options["spec"],
            job_status=JobStatus.QUEUED,
            idempotency_key=idempotency_key,
        )
        job.options = {**options, RESERVED_RENDER_MS: reserved_render_ms}
        db.jobs.append(job)
        return JobOut.model_validate(job, from_attributes=True)

    from video_studio import render_spec_api

    monkeypatch.setattr(render_spec_api, "queue", fake_queue)

    try:
        with TestClient(app) as client:
            yield SimpleNamespace(client=client, db=db, owner=owner, other=other, current=current, data_dir=tmp_path)
    finally:
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        get_settings.cache_clear()


def test_http_schema_validate_estimate_create_get_and_frame(api_env):
    c = api_env.client

    # 1. GET /v1/schemas/render-spec/1
    r = c.get("/v1/schemas/render-spec/1")
    assert r.status_code == 200
    assert r.json()["schema_version"] == "1"

    # 2. POST /v1/renders/validate (valid + invalid with JSON pointers)
    spec = _valid_spec(duration_ms=2000, width=320, height=480)
    r = c.post("/v1/renders/validate", json=spec)
    assert r.status_code == 200
    body = r.json()
    assert body["valid"] is True
    assert body["summary"]["duration_ms"] == 2000

    bad = _valid_spec()
    bad["output"]["width"] = 1081
    r = c.post("/v1/renders/validate", json=bad)
    assert r.status_code == 200
    assert r.json()["valid"] is False
    assert any(e["pointer"] == "/output/width" for e in r.json()["errors"])

    # 3. POST /v1/renders/estimate
    r = c.post("/v1/renders/estimate", json=spec)
    assert r.status_code == 200
    est = r.json()
    assert est["duration_ms"] == 2000
    assert est["frame_count"] == 60
    assert est["provider_cost_usd"] == 0.0
    assert est["quota"]["fits_quota"] is True

    # 4. POST /v1/renders + Idempotency-Key replay & 409 conflict
    r1 = c.post("/v1/renders", json=spec, headers={"Idempotency-Key": "render-key-1"})
    assert r1.status_code == 202, r1.text
    job1 = r1.json()
    assert job1["status"] == "queued"
    assert job1["kind"] == TIMELINE_RENDER_KIND

    r2 = c.post("/v1/renders", json=spec, headers={"Idempotency-Key": "render-key-1"})
    assert r2.status_code == 202
    assert r2.json()["id"] == job1["id"]

    different = _valid_spec(duration_ms=3000, width=320, height=480)
    r_conflict = c.post("/v1/renders", json=different, headers={"Idempotency-Key": "render-key-1"})
    assert r_conflict.status_code == 409

    # 5. GET /v1/renders/{id} (owner 200, other tenant 404)
    r_get = c.get(f"/v1/renders/{job1['id']}")
    assert r_get.status_code == 200
    assert r_get.json()["id"] == job1["id"]

    api_env.current["tenant_id"] = api_env.other.id
    assert c.get(f"/v1/renders/{job1['id']}").status_code == 404
    assert c.get(f"/v1/renders/{job1['id']}/frame?t=0.5").status_code == 404
    api_env.current["tenant_id"] = api_env.owner.id

    # 6. GET /v1/renders/{id}/frame?t= (queued live preview PNG + out-of-range 422)
    r_frame = c.get(f"/v1/renders/{job1['id']}/frame", params={"t": 0.5})
    assert r_frame.status_code == 200
    assert r_frame.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(r_frame.content)) as im:
        assert im.size == (320, 480)
        # First scene has solid_color #112233 at top-left corner away from title card
        px = im.getpixel((5, 5))
        assert px == (0x11, 0x22, 0x33)

    assert c.get(f"/v1/renders/{job1['id']}/frame", params={"t": 5.0}).status_code == 422

    # 7. After real render completes, GET /v1/renders/{id} has signed files & frame extracts from real MP4.
    job_obj = api_env.db.jobs[0]
    jdir = job_dir(api_env.data_dir, api_env.owner.id, job_obj.id)
    out_mp4 = jdir / "output.mp4"
    summary = render_spec_sync(RenderSpec.model_validate(spec), out_mp4, api_env.data_dir / "work_sync")
    job_obj.status = JobStatus.SUCCEEDED
    job_obj.progress = 1.0
    job_obj.result = {"file": "output.mp4", "duration_ms": summary["duration_ms"], "sha256": summary["sha256"]}

    r_done = c.get(f"/v1/renders/{job1['id']}")
    assert r_done.status_code == 200
    assert "output.mp4" in r_done.json()["files"]

    r_mp4_frame = c.get(f"/v1/renders/{job1['id']}/frame", params={"t": 1.5})
    assert r_mp4_frame.status_code == 200
    with Image.open(io.BytesIO(r_mp4_frame.content)) as im:
        assert im.size == (320, 480)


def test_http_create_render_tenant_isolation_for_missing_upload(api_env):
    missing_upload_spec = {
        "schema_version": "1",
        "tracks": [
            {
                "id": "v",
                "kind": "video",
                "clips": [
                    {
                        "kind": "image",
                        "upload_id": str(uuid.uuid4()),
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 2000,
                    }
                ],
            }
        ],
    }
    r = api_env.client.post("/v1/renders", json=missing_upload_spec)
    assert r.status_code == 404


def test_http_create_render_accepts_supported_provider_and_rejects_unsupported(api_env):
    supported_spec = {
        "schema_version": "1",
        "tracks": [
            {
                "id": "v",
                "kind": "video",
                "clips": [
                    {
                        "kind": "image",
                        "provider": {"name": "replicate", "prompt": "sunset over ocean"},
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 2000,
                    }
                ],
            }
        ],
    }
    r_ok = api_env.client.post("/v1/renders", json=supported_spec)
    assert r_ok.status_code == 202, r_ok.text

    unsupported_spec = {
        "schema_version": "1",
        "tracks": [
            {
                "id": "v",
                "kind": "video",
                "clips": [
                    {
                        "kind": "image",
                        "provider": {"name": "unknown_vendor", "prompt": "sunset"},
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 2000,
                    }
                ],
            }
        ],
    }
    r_bad = api_env.client.post("/v1/renders", json=unsupported_spec)
    assert r_bad.status_code == 422
    assert any(err["code"] == "provider_render_unsupported" for err in r_bad.json()["detail"])


def test_http_frame_refuses_failed_job(api_env):
    spec = _valid_spec(duration_ms=2000, width=320, height=480)
    failed = _make_job_obj(api_env.owner.id, spec, job_status=JobStatus.FAILED)
    api_env.db.jobs.append(failed)
    assert api_env.client.get(f"/v1/renders/{failed.id}/frame?t=0.5").status_code == 409


def test_http_frame_render_error_hides_stderr_and_logs_with_request_id(api_env, monkeypatch, caplog):
    from video_studio import render_spec_api
    from video_studio.render import RenderError

    spec = _valid_spec(duration_ms=2000, width=320, height=480)
    queued = _make_job_obj(api_env.owner.id, spec, job_status=JobStatus.QUEUED)
    api_env.db.jobs.append(queued)

    secret_stderr = "ffmpeg exited 1: /var/private/tenant-42/secret.mp4: Invalid filter graph"

    def _boom(*_a, **_kw):
        raise RenderError(secret_stderr)

    monkeypatch.setattr(render_spec_api, "render_preview_frame_png", _boom)

    with caplog.at_level(logging.ERROR, logger="video_studio.render_spec_api"):
        r = api_env.client.get(
            f"/v1/renders/{queued.id}/frame",
            params={"t": 0.5},
            headers={"X-Request-ID": "req-frame-err-1234"},
        )

    assert r.status_code == 500
    assert r.headers["x-request-id"] == "req-frame-err-1234"
    assert "/var/private/tenant-42" not in r.text
    assert "Invalid filter graph" not in r.text
    assert "ffmpeg exited 1" not in r.text

    body = r.json()
    assert body == {
        "detail": "frame preview failed",
        "error": {
            "code": "render_failed",
            "message": "frame preview failed",
            "status": 500,
            "retryable": True,
            "request_id": "req-frame-err-1234",
        },
    }

    err_records = [rec for rec in caplog.records if rec.name == "video_studio.render_spec_api"]
    assert len(err_records) == 1
    assert "req-frame-err-1234" in err_records[0].getMessage()
    assert getattr(err_records[0], "request_id", None) == "req-frame-err-1234"
    assert err_records[0].exc_info is not None
    assert secret_stderr in str(err_records[0].exc_info[1])

    # Without caller X-Request-ID, the generated request ID matches header and envelope.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="video_studio.render_spec_api"):
        r2 = api_env.client.get(f"/v1/renders/{queued.id}/frame", params={"t": 0.5})
    assert r2.status_code == 500
    body2 = r2.json()
    generated_rid = r2.headers["x-request-id"]
    assert generated_rid
    assert body2["error"]["code"] == "render_failed"
    assert body2["error"]["request_id"] == generated_rid
    assert any(generated_rid in rec.getMessage() for rec in caplog.records)


# ---------- Client methods tests ----------


def test_client_render_methods(tmp_path):
    calls: list[tuple[str, str, dict]] = []
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), dict(request.headers)))
        path = request.url.path
        if path == "/v1/schemas/render-spec/1":
            return httpx.Response(200, json={"schema_version": "1", "type": "object"})
        if path == "/v1/renders/validate":
            return httpx.Response(200, json={"valid": True, "errors": []})
        if path == "/v1/renders/estimate":
            return httpx.Response(200, json={"duration_ms": 3000, "provider_cost_usd": 0.0})
        if path == "/v1/renders":
            assert request.headers.get("idempotency-key") == "idem-99"
            return httpx.Response(202, json={"id": "r-1", "status": "queued"})
        if path == "/v1/renders/r-1":
            return httpx.Response(200, json={"id": "r-1", "status": "succeeded"})
        if path == "/v1/renders/r-1/frame":
            assert request.url.params.get("t") == "1.5"
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    cli = Client(ClientConfig("http://api.test", "k"), http=http)

    assert cli.render_spec_schema()["schema_version"] == "1"
    assert cli.validate_render(_valid_spec())["valid"] is True
    assert cli.estimate_render(_valid_spec())["duration_ms"] == 3000
    assert cli.submit_render(_valid_spec(), idempotency_key="idem-99")["id"] == "r-1"
    assert cli.render_job("r-1", wait_s=5)["status"] == "succeeded"
    assert cli.render_frame("r-1", t=1.5) == png_bytes
    dest = tmp_path / "preview.png"
    assert cli.render_frame("r-1", t=1.5, dest=dest) == dest
    assert dest.read_bytes() == png_bytes
    assert len(calls) == 7


def test_client_render_spec_schema_uses_fixed_v1_route():
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"schema_version": "1", "type": "object"})

    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    cli = Client(ClientConfig("http://api.test", "k"), http=http)

    sig = inspect.signature(Client.render_spec_schema)
    assert list(sig.parameters) == ["self"]
    assert cli.render_spec_schema()["schema_version"] == "1"
    assert seen == [("GET", "/v1/schemas/render-spec/1")]
    with pytest.raises(TypeError):
        cli.render_spec_schema("2")  # type: ignore[call-arg]
