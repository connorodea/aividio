"""Unit, migration, HTTP API (CRUD/merge/batch/idempotency/404), and 9:16 MP4 tests for render templates."""

from __future__ import annotations

import math
import struct
import subprocess
import uuid
from datetime import UTC, date, datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, create_engine, event, inspect
from sqlalchemy.orm import Session

from video_studio.api import JobOut, app, current_tenant
from video_studio.config import Settings, get_settings
from video_studio.db import Base, Job, JobStatus, Tenant, get_session
from video_studio.quotas import Usage
from video_studio.render import _ffmpeg, probe
from video_studio.render_spec import RenderSpec
from video_studio.render_spec_job import render_spec_sync
from video_studio.render_templates import (
    MergeError,
    MergeVariableSpec,
    extract_placeholders,
    merge_template,
    parse_batch_inputs,
    validate_template_definition,
)
from video_studio.usage import RESERVED_RENDER_MS, TIMELINE_RENDER_KIND


def _sample_blueprint() -> dict:
    return {
        "schema_version": "2",
        "name": "{{headline}}",
        "seed": 42,
        "output": {
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "format": "mp4",
            "background": "{{bg_color}}",
            "audio_sample_rate": 44100,
            "audio_channels": 2,
        },
        "tracks": [
            {
                "id": "visuals",
                "kind": "video",
                "z_index": 0,
                "clips": [
                    {
                        "id": "bg",
                        "kind": "image",
                        "solid_color": "{{bg_color}}",
                        "start_ms": 0,
                        "in_ms": 0,
                        "duration_ms": "{{duration_ms}}",
                    }
                ],
            },
            {
                "id": "badge",
                "kind": "shape",
                "z_index": 5,
                "clips": [
                    {
                        "id": "pill_badge",
                        "kind": "shape",
                        "shape": "pill",
                        "width": 400,
                        "height": 100,
                        "fill_color": "{{accent_color}}",
                        "start_ms": 0,
                        "duration_ms": "{{duration_ms}}",
                        "transform": {"anchor": "top_center", "y": 140},
                    }
                ],
            },
            {
                "id": "audio_bed",
                "kind": "audio",
                "clips": [
                    {
                        "id": "tone",
                        "kind": "audio",
                        "tone_hz": "{{tone_hz}}",
                        "start_ms": 0,
                        "duration_ms": "{{duration_ms}}",
                        "gain_db": -8.0,
                    }
                ],
            },
            {
                "id": "captions",
                "kind": "caption",
                "clips": [
                    {
                        "id": "cap1",
                        "kind": "caption",
                        "text": "{{caption_text}} (#{{episode}})",
                        "start_ms": 0,
                        "duration_ms": "{{duration_ms}}",
                    }
                ],
            },
        ],
    }


def _sample_vars() -> list[dict]:
    return [
        {"name": "headline", "type": "string", "required": True},
        {"name": "bg_color", "type": "color", "required": False, "default": "#0E1A30"},
        {"name": "accent_color", "type": "color", "required": False, "default": "#22DD88"},
        {"name": "duration_ms", "type": "integer", "required": False, "default": 2000},
        {"name": "tone_hz", "type": "number", "required": False, "default": 440.0},
        {"name": "caption_text", "type": "string", "required": True},
        {"name": "episode", "type": "integer", "required": False, "default": 1},
    ]


# ---------- Pure unit tests for {{merge}} substitution ----------


def test_extract_and_typed_merge_substitution():
    bp = _sample_blueprint()
    assert extract_placeholders(bp) == [
        "accent_color",
        "bg_color",
        "caption_text",
        "duration_ms",
        "episode",
        "headline",
        "tone_hz",
    ]
    declared = validate_template_definition(bp, [MergeVariableSpec.model_validate(v) for v in _sample_vars()])
    merged = merge_template(
        bp,
        declared,
        {
            "headline": "Launch Day",
            "caption_text": "Hello Agents",
            "duration_ms": 2500,
            "tone_hz": 523.25,
            "episode": 7,
        },
    )
    assert merged["name"] == "Launch Day"
    assert merged["output"]["background"] == "#0E1A30"  # default applied
    assert merged["tracks"][0]["clips"][0]["duration_ms"] == 2500  # whole-value integer preserved
    assert isinstance(merged["tracks"][0]["clips"][0]["duration_ms"], int)
    assert merged["tracks"][2]["clips"][0]["tone_hz"] == pytest.approx(523.25)
    assert merged["tracks"][3]["clips"][0]["text"] == "Hello Agents (#7)"

    # Missing required var fails cleanly.
    with pytest.raises(MergeError, match="caption_text"):
        merge_template(bp, declared, {"headline": "Missing caption"})

    # Wrong scalar type fails cleanly.
    with pytest.raises(MergeError, match="integer"):
        merge_template(bp, declared, {"headline": "Bad", "caption_text": "Ok", "duration_ms": "not-an-int"})

    # Unknown variable fails cleanly.
    with pytest.raises(MergeError, match="unknown"):
        merge_template(bp, declared, {"headline": "Ok", "caption_text": "Ok", "extra": 123})


def test_csv_batch_parsing_and_coercion():
    csv_text = "headline,caption_text,duration_ms,episode\nFirst Video,One,2000,1\nSecond Video,Two,3000,2\n"
    rows, from_csv = parse_batch_inputs(csv_data=csv_text)
    assert from_csv is True
    assert len(rows) == 2

    declared = [MergeVariableSpec.model_validate(v) for v in _sample_vars()]
    merged = merge_template(_sample_blueprint(), declared, rows[1], from_csv=True)
    assert merged["name"] == "Second Video"
    assert merged["tracks"][0]["clips"][0]["duration_ms"] == 3000
    assert merged["tracks"][3]["clips"][0]["text"] == "Two (#2)"


# ---------- Migration test (SQLite upgrade & downgrade) ----------


def test_render_templates_migration_upgrade_and_downgrade(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rt-mig.sqlite'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        meta = MetaData()
        Table(
            "tenants",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("name", String(200), nullable=False),
            Column("plan", String(32), nullable=False),
            Column("created_at", DateTime(timezone=True), nullable=False),
        )
        meta.create_all(engine)

        migration = import_module("migrations.versions.render_templates_01")
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()

        insp = inspect(engine)
        assert insp.has_table("render_templates")
        assert insp.has_table("render_template_batches")

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()

        insp2 = inspect(engine)
        assert not insp2.has_table("render_templates")
        assert not insp2.has_table("render_template_batches")
    finally:
        engine.dispose()


# ---------- HTTP API tests: CRUD, merge, batch, idempotency, cross-tenant 404 ----------


@pytest.fixture
def rt_api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'rt-api.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    owner = Tenant(id=uuid.uuid4(), name="owner-co", plan="pro", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    other = Tenant(id=uuid.uuid4(), name="other-co", plan="pro", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    with Session(engine, expire_on_commit=False) as s:
        s.add_all([owner, other])
        s.commit()

    current = {"tenant_id": owner.id}

    def override_tenant() -> uuid.UUID:
        return current["tenant_id"]

    def override_session():
        with Session(engine, expire_on_commit=False) as s:
            try:
                yield s
                if s.is_active:
                    s.commit()
            except Exception:
                s.rollback()
                raise

    app.dependency_overrides[current_tenant] = override_tenant
    app.dependency_overrides[get_session] = override_session
    get_settings.cache_clear()
    monkeypatch.setattr(
        "video_studio.render_template_api.get_settings",
        lambda: Settings(data_dir=tmp_path, signing_secret="a" * 40),
    )
    monkeypatch.setattr(
        "video_studio.render_spec_api.get_settings",
        lambda: Settings(data_dir=tmp_path, signing_secret="a" * 40),
    )
    monkeypatch.setattr(
        "video_studio.render_template_api.current_usage",
        lambda *_a, **_kw: Usage(period_start=date(2026, 12, 1), render_seconds_used=0, jobs_running=0),
    )
    monkeypatch.setattr(
        "video_studio.render_spec.current_usage",
        lambda *_a, **_kw: Usage(period_start=date(2026, 12, 1), render_seconds_used=0, jobs_running=0),
    )

    def fake_queue(
        db: Session,
        tenant_id: uuid.UUID,
        kind: str,
        topic: str,
        options: dict,
        idem_key,
        *,
        reserved_render_ms: int = 0,
    ):
        now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        job = Job(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            topic=topic,
            template="bold",
            kind=kind,
            status=JobStatus.QUEUED,
            progress=0.0,
            attempts=0,
            options={**options, RESERVED_RENDER_MS: reserved_render_ms},
            idempotency_key=idem_key,
            created_at=now,
        )
        db.add(job)
        db.flush()
        return JobOut(
            id=job.id,
            topic=job.topic,
            template=job.template,
            source_job_id=None,
            status=job.status.value,
            stage=None,
            progress=0.0,
            detail=None,
            attempts=0,
            error=None,
            result=None,
            created_at=now,
            started_at=None,
            finished_at=None,
            source_upload_id=None,
            options=job.options,
        )

    monkeypatch.setattr("video_studio.render_template_api.queue", fake_queue)

    try:
        with TestClient(app) as client:
            yield SimpleNamespace(client=client, owner=owner, other=other, current=current, data_dir=tmp_path)
    finally:
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        get_settings.cache_clear()
        engine.dispose()


def test_http_render_templates_crud_merge_batch_idempotency_and_cross_tenant_404(rt_api_env):
    c = rt_api_env.client

    # 1. Create template (201) + duplicate name conflict (409).
    create_body = {
        "name": "Promo Short",
        "description": "Vertical 9:16 promo blueprint",
        "spec_template": _sample_blueprint(),
        "variables": _sample_vars(),
    }
    r_create = c.post("/v1/render-templates", json=create_body)
    assert r_create.status_code == 201, r_create.text
    tpl = r_create.json()
    tid = tpl["id"]
    assert tpl["name"] == "Promo Short"
    assert tpl["version"] == 1
    assert len(tpl["variables"]) == 7

    assert c.post("/v1/render-templates", json=create_body).status_code == 409

    # 2. List & get owned template.
    r_list = c.get("/v1/render-templates")
    assert r_list.status_code == 200
    assert [t["id"] for t in r_list.json()] == [tid]
    assert c.get(f"/v1/render-templates/{tid}").status_code == 200

    # 3. Cross-tenant 404 isolation on EVERY template endpoint!
    rt_api_env.current["tenant_id"] = rt_api_env.other.id
    assert c.get("/v1/render-templates").json() == []
    assert c.get(f"/v1/render-templates/{tid}").status_code == 404
    assert c.patch(f"/v1/render-templates/{tid}", json={"description": "hack"}).status_code == 404
    assert c.delete(f"/v1/render-templates/{tid}").status_code == 404
    assert (
        c.post(
            f"/v1/render-templates/{tid}/preview", json={"variables": {"headline": "X", "caption_text": "Y"}}
        ).status_code
        == 404
    )
    assert (
        c.post(
            f"/v1/render-templates/{tid}/render", json={"variables": {"headline": "X", "caption_text": "Y"}}
        ).status_code
        == 404
    )
    assert (
        c.post(f"/v1/render-templates/{tid}/batch", json={"rows": [{"headline": "X", "caption_text": "Y"}]}).status_code
        == 404
    )
    rt_api_env.current["tenant_id"] = rt_api_env.owner.id

    # 4. PATCH updates description and bumps version to 2.
    r_patch = c.patch(f"/v1/render-templates/{tid}", json={"description": "Updated v2"})
    assert r_patch.status_code == 200
    assert r_patch.json()["version"] == 2
    assert r_patch.json()["description"] == "Updated v2"

    # 5. Preview dry-run merge returns validated RenderSpec.
    r_prev = c.post(
        f"/v1/render-templates/{tid}/preview",
        json={"variables": {"headline": "Preview Title", "caption_text": "Hello Preview"}},
    )
    assert r_prev.status_code == 200
    prev = r_prev.json()
    assert prev["validation"]["valid"] is True
    assert prev["spec"]["name"] == "Preview Title"
    assert prev["template_version"] == 2

    # 6. Single /render with Idempotency-Key replay (202 same job) and mismatch (409).
    render_vars = {"variables": {"headline": "Episode One", "caption_text": "Ship fast", "episode": 1}}
    r_ren1 = c.post(f"/v1/render-templates/{tid}/render", json=render_vars, headers={"Idempotency-Key": "tpl-ren-1"})
    assert r_ren1.status_code == 202, r_ren1.text
    job1 = r_ren1.json()
    assert job1["kind"] == TIMELINE_RENDER_KIND

    r_ren2 = c.post(f"/v1/render-templates/{tid}/render", json=render_vars, headers={"Idempotency-Key": "tpl-ren-1"})
    assert r_ren2.status_code == 202
    assert r_ren2.json()["id"] == job1["id"]

    r_ren_conflict = c.post(
        f"/v1/render-templates/{tid}/render",
        json={"variables": {"headline": "Different", "caption_text": "Ship fast"}},
        headers={"Idempotency-Key": "tpl-ren-1"},
    )
    assert r_ren_conflict.status_code == 409

    # 7. Batch render (JSON rows + one invalid row) with Idempotency-Key replay (202 same batch) & 409 conflict!
    batch_body = {
        "name": "Q1 Batch",
        "rows": [
            {"headline": "Row 1", "caption_text": "First caption", "episode": 1},
            {"headline": "Row 2", "caption_text": "Second caption", "episode": 2},
            {"headline": "Row 3 missing caption"},
        ],
    }
    r_b1 = c.post(f"/v1/render-templates/{tid}/batch", json=batch_body, headers={"Idempotency-Key": "tpl-batch-1"})
    assert r_b1.status_code == 202, r_b1.text
    b1 = r_b1.json()
    assert b1["row_count"] == 3
    assert b1["queued_count"] == 2
    assert b1["rejected_count"] == 1
    assert b1["rows"][0]["status"] == "queued"
    assert b1["rows"][2]["status"] == "rejected"

    r_b2 = c.post(f"/v1/render-templates/{tid}/batch", json=batch_body, headers={"Idempotency-Key": "tpl-batch-1"})
    assert r_b2.status_code == 202
    assert r_b2.json()["id"] == b1["id"]
    assert [r["job_id"] for r in r_b2.json()["rows"]] == [r["job_id"] for r in b1["rows"]]

    r_b_conflict = c.post(
        f"/v1/render-templates/{tid}/batch",
        json={"rows": [{"headline": "Other", "caption_text": "Other"}]},
        headers={"Idempotency-Key": "tpl-batch-1"},
    )
    assert r_b_conflict.status_code == 409

    # 8. Batch render from CSV string.
    csv_body = {"csv": "headline,caption_text,episode\nCSV One,Caption A,10\nCSV Two,Caption B,11\n"}
    r_csv = c.post(f"/v1/render-templates/{tid}/batch", json=csv_body, headers={"Idempotency-Key": "tpl-batch-csv"})
    assert r_csv.status_code == 202, r_csv.text
    assert r_csv.json()["queued_count"] == 2
    assert r_csv.json()["rejected_count"] == 0

    # 9. Delete template -> 204, subsequent GET -> 404.
    assert c.delete(f"/v1/render-templates/{tid}").status_code == 204
    assert c.get(f"/v1/render-templates/{tid}").status_code == 404


# ---------- Real playable 9:16 MP4 rendered from merged template with audio + captions ----------


def _audio_rms(mp4_path: Path) -> float:
    raw = subprocess.check_output(
        [_ffmpeg(), "-v", "error", "-i", str(mp4_path), "-vn", "-ac", "1", "-ar", "44100", "-f", "s16le", "pipe:1"],
        timeout=30,
    )
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


@pytest.mark.render
def test_playable_9_16_mp4_from_merged_template_with_audio_and_captions(tmp_path: Path):
    declared = validate_template_definition(
        _sample_blueprint(), [MergeVariableSpec.model_validate(v) for v in _sample_vars()]
    )
    merged = merge_template(
        _sample_blueprint(),
        declared,
        {
            "headline": "AIVIDIO Template Render",
            "bg_color": "#101E38",
            "accent_color": "#00D48A",
            "duration_ms": 2500,
            "tone_hz": 440.0,
            "caption_text": "Merged template 9:16 video with audio",
            "episode": 42,
        },
    )
    spec = RenderSpec.model_validate(merged)
    out_mp4 = tmp_path / "template_merged_9x16.mp4"
    summary = render_spec_sync(spec, out_mp4, tmp_path / "work_tpl", timeout_s=120)

    assert out_mp4.is_file() and out_mp4.stat().st_size > 10_000
    info = probe(out_mp4)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert v["codec_name"] == "h264"
    assert v["pix_fmt"] == "yuv420p"
    assert a["codec_name"] == "aac"
    assert int(a["sample_rate"]) == 44100
    assert abs(float(info["format"]["duration"]) - 2.5) <= 0.15
    assert _audio_rms(out_mp4) > 0.01
    assert summary["sha256"]
