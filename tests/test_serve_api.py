"""Tests for the durable Serve Asset Registry API (`/v1/serve/*`):
durable metadata (codec, dimensions, bytes, SHA-256, signed/CDN URLs, retention TTL),
render asset lookup, asset deletion, retention expiry sweep, signed media download,
and cross-tenant 404 isolation."""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from video_studio.api import app, current_tenant
from video_studio.config import get_settings
from video_studio.db import (
    Base,
    DestinationDelivery,
    Job,
    JobStatus,
    ServeAsset,
    Tenant,
    TenantDestination,
    Upload,
    get_session,
    utcnow,
)
from video_studio.render import _ffmpeg
from video_studio.serve_api import expire_serve_assets, register_serve_asset, serve_asset_dir
from video_studio.storage import job_dir
from video_studio.usage import TIMELINE_RENDER_KIND


def _make_sample_mp4(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1.2:size=320x180:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.2:sample_rate=44100",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(dest),
        ],
        capture_output=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return dest


@pytest.fixture
def serve_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("VS_SIGNING_SECRET", "s" * 40)
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "http://testserver")
    monkeypatch.setenv("VS_CDN_BASE_URL", "https://cdn.example.com")
    get_settings.cache_clear()

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        engine,
        tables=[t.__table__ for t in (Tenant, Upload, Job, ServeAsset, TenantDestination, DestinationDelivery)],
    )
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    with SessionLocal() as db:
        t1 = Tenant(name="Tenant One", plan="pro")
        t2 = Tenant(name="Tenant Two", plan="pro")
        db.add_all([t1, t2])
        db.commit()
        t1_id, t2_id = t1.id, t2.id

    active = {"id": t1_id}

    def _override_session():
        with SessionLocal() as s:
            yield s
            if s.is_active:
                s.commit()

    app.dependency_overrides[current_tenant] = lambda: active["id"]
    app.dependency_overrides[get_session] = _override_session

    try:
        with TestClient(app) as client:
            yield client, SessionLocal, active, t1_id, t2_id, tmp_path
    finally:
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        get_settings.cache_clear()


def test_serve_assets_lifecycle_metadata_signed_download_and_cross_tenant_404(serve_env):
    client, SessionLocal, active, t1_id, t2_id, tmp_path = serve_env
    settings = get_settings()

    sample = _make_sample_mp4(tmp_path / "render_out.mp4")
    expected_sha = hashlib.sha256(sample.read_bytes()).hexdigest()
    expected_bytes = sample.stat().st_size

    with SessionLocal() as db:
        row = register_serve_asset(
            db,
            settings,
            tenant_id=t1_id,
            source_path=sample,
            filename="output.mp4",
            kind="render",
            retention_ttl_s=86400,
            meta={"preset": "vertical"},
        )
        db.commit()
        asset_id = str(row.id)

    # 1. List assets
    listed = client.get("/v1/serve/assets")
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == asset_id

    # 2. Inspect asset metadata (codec, dims, bytes, sha256, signed + CDN URLs, retention TTL)
    detail = client.get(f"/v1/serve/assets/{asset_id}")
    assert detail.status_code == 200
    doc = detail.json()
    assert doc["kind"] == "render"
    assert doc["filename"] == "output.mp4"
    assert doc["size_bytes"] == expected_bytes
    assert doc["sha256"] == expected_sha
    assert doc["width"] == 320 and doc["height"] == 180
    assert doc["video_codec"] == "h264"
    assert doc["audio_codec"] == "aac"
    assert doc["duration_ms"] >= 1000
    assert doc["fps"] == 30.0
    assert doc["retention_ttl_s"] == 86400
    assert doc["expires_at"] is not None
    assert doc["cdn_url"].startswith("https://cdn.example.com/tenants/")
    assert doc["signed_url"].startswith("http://testserver/v1/serve/media/")
    assert doc["url"] == doc["cdn_url"]

    # 3. Signed media download streams exact bytes; tampered token returns 403
    dl = client.get(doc["signed_url"])
    assert dl.status_code == 200
    assert dl.content == sample.read_bytes()
    assert client.get("/v1/serve/media/invalid.token").status_code == 403

    # 4. Cross-tenant 404 isolation
    active["id"] = t2_id
    assert client.get("/v1/serve/assets").json() == []
    assert client.get(f"/v1/serve/assets/{asset_id}").status_code == 404
    assert client.delete(f"/v1/serve/assets/{asset_id}").status_code == 404

    # 5. Owner deletes asset -> 204, subsequent GET -> 404, file removed on disk
    active["id"] = t1_id
    deleted = client.delete(f"/v1/serve/assets/{asset_id}")
    assert deleted.status_code == 204
    assert client.get(f"/v1/serve/assets/{asset_id}").status_code == 404
    assert not serve_asset_dir(settings.data_dir, t1_id, uuid.UUID(asset_id)).exists()


def test_serve_render_auto_registers_and_enforces_cross_tenant_404(serve_env):
    client, SessionLocal, active, t1_id, t2_id, _tmp = serve_env
    settings = get_settings()

    with SessionLocal() as db:
        job = Job(
            tenant_id=t1_id,
            topic="Serve Render Lookup",
            kind=TIMELINE_RENDER_KIND,
            status=JobStatus.SUCCEEDED,
            result={"file": "output.mp4", "duration_ms": 1200},
        )
        db.add(job)
        db.flush()
        jdir = job_dir(settings.data_dir, t1_id, job.id)
        _make_sample_mp4(jdir / "output.mp4")

        dest = TenantDestination(
            tenant_id=t1_id,
            name="s3-out",
            kind="s3",
            config={"bucket": "b1", "region": "us-east-1"},
            credentials_sealed="v1:placeholder",
            enabled=True,
        )
        db.add(dest)
        db.flush()
        delivery = DestinationDelivery(
            tenant_id=t1_id,
            destination_id=dest.id,
            job_id=job.id,
            source_file="output.mp4",
            remote_key="renders/output.mp4",
            status="delivered",
            attempts=1,
            receipt={"etag": "abc"},
        )
        db.add(delivery)
        db.commit()
        render_id = str(job.id)

    resp = client.get(f"/v1/serve/renders/{render_id}")
    assert resp.status_code == 200, resp.text
    doc = resp.json()
    assert doc["render_id"] == render_id
    assert doc["job_status"] == "succeeded"
    assert len(doc["assets"]) == 1
    assert doc["assets"][0]["filename"] == "output.mp4"
    assert doc["assets"][0]["video_codec"] == "h264"
    assert len(doc["deliveries"]) == 1
    assert doc["deliveries"][0]["status"] == "delivered"

    # Cross-tenant render lookup returns 404.
    active["id"] = t2_id
    assert client.get(f"/v1/serve/renders/{render_id}").status_code == 404


def test_serve_retention_expiry_sweep_removes_expired_assets(serve_env):
    client, SessionLocal, _active, t1_id, _t2, tmp_path = serve_env
    settings = get_settings()
    sample = _make_sample_mp4(tmp_path / "ephemeral.mp4")

    with SessionLocal() as db:
        row = register_serve_asset(
            db,
            settings,
            tenant_id=t1_id,
            source_path=sample,
            filename="ephemeral.mp4",
            kind="cfr_proxy",
            retention_ttl_s=60,
        )
        # Backdate expires_at to the past.
        row.expires_at = utcnow() - timedelta(seconds=10)
        db.commit()
        aid = row.id

    # Default listing hides expired assets; include_expired=true reveals them until sweep runs.
    assert client.get("/v1/serve/assets").json() == []
    assert len(client.get("/v1/serve/assets?include_expired=true").json()) == 1

    with SessionLocal() as db:
        removed = expire_serve_assets(db, settings)
        db.commit()
    assert removed == 1
    assert not serve_asset_dir(settings.data_dir, t1_id, aid).exists()
    assert client.get(f"/v1/serve/assets/{aid}").status_code == 404
