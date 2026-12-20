"""Tests for tenant-owned encrypted delivery destinations, SSRF rejection,
mocked S3/R2 & signed HTTP push deliveries with retries, cross-tenant 404 isolation,
RenderSpec.output.destinations[] wiring, and Alembic migration."""

from __future__ import annotations

import hashlib
import hmac
import socket
import uuid
from datetime import UTC, datetime
from pathlib import Path

import boto3
import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from moto import mock_aws
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from video_studio import destinations as dest_mod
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
)
from video_studio.destinations import (
    DestinationSSRFError,
    execute_delivery,
    open_credentials,
    push_file_to_destination,
    sign_http_push,
)
from video_studio.providers import netguard
from video_studio.render_spec import validate_spec_payload
from video_studio.storage import job_dir
from video_studio.tenant_secrets import SecretError
from video_studio.usage import TIMELINE_RENDER_KIND


def _make_sqlite_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        engine,
        tables=[t.__table__ for t in (Tenant, Upload, Job, ServeAsset, TenantDestination, DestinationDelivery)],
    )
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def _fake_dns(mapping: dict[str, list[str]]):
    def _resolve(host: str, port: int, proto: int = 0):
        if host in mapping:
            return [
                (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, proto, "", (ip, port))
                for ip in mapping[host]
            ]
        # Allow literal IP addresses directly so private-IP checks exercise netguard's IP check.
        try:
            import ipaddress

            ip_obj = ipaddress.ip_address(host)
            fam = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
            return [(fam, socket.SOCK_STREAM, proto, "", (str(ip_obj), port))]
        except ValueError:
            raise socket.gaierror(f"unmapped host {host}") from None

    return _resolve


@pytest.fixture
def dest_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("VS_SIGNING_SECRET", "s" * 40)
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "http://testserver")
    get_settings.cache_clear()

    engine, SessionLocal = _make_sqlite_db()
    with SessionLocal() as db:
        t1 = Tenant(name="Tenant One", plan="pro")
        t2 = Tenant(name="Tenant Two", plan="pro")
        db.add_all([t1, t2])
        db.commit()
        t1_id, t2_id = t1.id, t2.id

    active_tenant = {"id": t1_id}

    def _override_session():
        with SessionLocal() as s:
            yield s
            if s.is_active:
                s.commit()

    app.dependency_overrides[current_tenant] = lambda: active_tenant["id"]
    app.dependency_overrides[get_session] = _override_session

    monkeypatch.setattr(
        netguard,
        "_resolve",
        _fake_dns(
            {
                "hooks.example.com": ["93.184.216.34"],
                "cdn.example.com": ["93.184.216.35"],
                "s3.example.com": ["93.184.216.36"],
                "acct123.r2.cloudflarestorage.com": ["104.18.10.20"],
                "storage.googleapis.com": ["142.250.80.16"],
                "myacct.blob.core.windows.net": ["20.60.10.5"],
                "api.mux.com": ["35.190.10.10"],
                "storage.mux.com": ["35.190.10.11"],
                "api.vimeo.com": ["151.101.1.10"],
                "upload.vimeo.com": ["151.101.1.11"],
                "internal.corp": ["10.0.0.42"],
                "loop.example.com": ["127.0.0.1"],
                "nat64.example.com": ["64:ff9b::7f00:1"],
                "localhost": ["127.0.0.1"],
            }
        ),
    )

    try:
        with TestClient(app) as client:
            yield client, SessionLocal, active_tenant, t1_id, t2_id, tmp_path
    finally:
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        monkeypatch.setattr(dest_mod, "_http_transport", None)
        monkeypatch.setattr(dest_mod, "_s3_client_factory", None)
        get_settings.cache_clear()


# ------------------------------------------------------------------ SSRF rejection


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://hooks.example.com/upload",
        "file:///etc/passwd",
        "ftp://hooks.example.com/video.mp4",
        "https://127.0.0.1/hook",
        "https://[::1]/hook",
        "https://localhost/hook",
        "https://10.0.0.1/hook",
        "https://172.16.0.5/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://internal.corp/hook",
        "https://loop.example.com/hook",
        "https://nat64.example.com/hook",
        "https://user:pass@hooks.example.com/hook",
    ],
)
def test_destination_create_rejects_ssrf_urls_with_422(dest_env, bad_url):
    client, _sl, _active, _t1, _t2, _tmp = dest_env
    resp = client.post(
        "/v1/destinations",
        json={
            "name": "bad-dest",
            "kind": "http_push",
            "config": {"url": bad_url},
            "credentials": {"signing_secret": "top-secret-value-never-echo"},
        },
    )
    assert resp.status_code == 422, resp.text
    assert "top-secret-value-never-echo" not in resp.text


def test_destination_s3_endpoint_rejects_ssrf_with_422(dest_env):
    client, _sl, _active, _t1, _t2, _tmp = dest_env
    resp = client.post(
        "/v1/destinations",
        json={
            "name": "bad-s3",
            "kind": "s3",
            "config": {"bucket": "my-bucket", "endpoint_url": "https://169.254.169.254"},
            "credentials": {"access_key_id": "AKIA123456", "secret_access_key": "super-secret-s3"},
        },
    )
    assert resp.status_code == 422
    assert "super-secret-s3" not in resp.text


def test_http_push_redirect_to_private_ip_is_rejected_and_not_followed(dest_env, monkeypatch):
    client, SessionLocal, _active, t1_id, _t2, tmp_path = dest_env
    called_targets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_targets.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/internal-secret"})

    monkeypatch.setattr(dest_mod, "_http_transport", httpx.MockTransport(handler))

    r = client.post(
        "/v1/destinations",
        json={
            "name": "redir-hook",
            "kind": "http_push",
            "config": {"url": "https://hooks.example.com/ingest"},
            "credentials": {"signing_secret": "whsec_test_12345"},
        },
    )
    assert r.status_code == 201
    dest_id = uuid.UUID(r.json()["id"])

    payload_file = tmp_path / "out.mp4"
    payload_file.write_bytes(b"\x00\x00\x00\x18ftypmp42fake-video-bytes")

    with SessionLocal() as db:
        dest = db.get(TenantDestination, dest_id)
        assert dest is not None
        creds = open_credentials(get_settings().signing_secret, t1_id, dest.credentials_sealed)
        outcome = push_file_to_destination(
            dest,
            creds,
            payload_file,
            delivery_id=uuid.uuid4(),
            job_id=uuid.uuid4(),
            filename="output.mp4",
        )
    assert outcome.ok is False
    assert outcome.retryable is False
    assert "ssrf rejected" in (outcome.error or "").lower()
    # Must NOT have issued a second request to 127.0.0.1.
    assert len(called_targets) == 1
    assert "127.0.0.1" not in called_targets[0]


def test_http_push_redirect_to_file_scheme_is_rejected(dest_env, monkeypatch):
    _client, _sl, _active, _t1, _t2, _tmp = dest_env

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "file:///etc/passwd"})

    with pytest.raises(DestinationSSRFError):
        dest_mod._send_public_https_request(
            "POST",
            "https://hooks.example.com/ingest",
            content=b"hello",
            transport=httpx.MockTransport(handler),
        )


# ------------------------------------------------------------------ Credentials encryption & redaction


def test_credentials_are_sealed_with_tenant_aad_and_never_echoed(dest_env):
    client, SessionLocal, _active, t1_id, t2_id, _tmp = dest_env
    secret_val = "sk_super_secret_do_not_leak_987654"

    # Putting secrets in config is rejected.
    bad = client.post(
        "/v1/destinations",
        json={
            "name": "leak-cfg",
            "kind": "s3",
            "config": {"bucket": "my-bucket", "secret_access_key": secret_val},
            "credentials": {"access_key_id": "AKIA1", "secret_access_key": secret_val},
        },
    )
    assert bad.status_code == 422
    assert secret_val not in bad.text

    created = client.post(
        "/v1/destinations",
        json={
            "name": "prod-s3",
            "kind": "s3",
            "config": {"bucket": "customer-renders", "region": "us-east-1", "prefix": "exports"},
            "credentials": {"access_key_id": "AKIA_CUSTOMER_1", "secret_access_key": secret_val},
        },
    )
    assert created.status_code == 201, created.text
    doc = created.json()
    assert secret_val not in created.text
    assert "AKIA_CUSTOMER_1" not in created.text
    assert doc["has_credentials"] is True
    assert doc["credential_keys"] == ["access_key_id", "secret_access_key"]

    # Stored ciphertext is AES-256-GCM ("v1:...") bound to tenant_id AAD.
    with SessionLocal() as db:
        row = db.get(TenantDestination, uuid.UUID(doc["id"]))
        assert row is not None
        assert row.credentials_sealed.startswith("v1:")
        assert secret_val not in row.credentials_sealed
        opened = open_credentials(get_settings().signing_secret, t1_id, row.credentials_sealed)
        assert opened["secret_access_key"] == secret_val
        with pytest.raises(SecretError):
            open_credentials(get_settings().signing_secret, t2_id, row.credentials_sealed)

    # GET & list never leak credentials.
    fetched = client.get(f"/v1/destinations/{doc['id']}")
    assert fetched.status_code == 200
    assert secret_val not in fetched.text
    listed = client.get("/v1/destinations")
    assert listed.status_code == 200
    assert secret_val not in listed.text


# ------------------------------------------------------------------ Mocked S3/R2 (moto) + Signed HTTP push + Retries


def test_moto_s3_and_r2_delivery_records_durable_receipts(dest_env, monkeypatch):
    client, SessionLocal, _active, t1_id, _t2, tmp_path = dest_env
    settings = get_settings()

    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="tenant-s3-bucket")
        s3.create_bucket(Bucket="tenant-r2-bucket")

        # Inject moto's S3 client via factory hook so R2 custom endpoint also hits moto cleanly.
        monkeypatch.setattr(dest_mod, "_s3_client_factory", lambda **_kw: s3)

        r_s3 = client.post(
            "/v1/destinations",
            json={
                "name": "my-s3",
                "kind": "s3",
                "config": {"bucket": "tenant-s3-bucket", "region": "us-east-1", "prefix": "videos"},
                "credentials": {"access_key_id": "test", "secret_access_key": "test"},
            },
        )
        assert r_s3.status_code == 201
        s3_dest_id = uuid.UUID(r_s3.json()["id"])

        r_r2 = client.post(
            "/v1/destinations",
            json={
                "name": "my-r2",
                "kind": "r2",
                "config": {"account_id": "acct123", "bucket": "tenant-r2-bucket", "prefix": "renders"},
                "credentials": {"access_key_id": "test", "secret_access_key": "test"},
            },
        )
        assert r_r2.status_code == 201
        r2_dest_id = uuid.UUID(r_r2.json()["id"])

        mp4_bytes = b"\x00\x00\x00\x18ftypmp42moto-s3-r2-render-bytes"
        expected_sha = hashlib.sha256(mp4_bytes).hexdigest()

        with SessionLocal() as db:
            job = Job(
                tenant_id=t1_id,
                topic="S3/R2 Delivery Test",
                kind=TIMELINE_RENDER_KIND,
                status=JobStatus.SUCCEEDED,
            )
            db.add(job)
            db.flush()
            jdir = job_dir(settings.data_dir, t1_id, job.id)
            jdir.mkdir(parents=True, exist_ok=True)
            out_file = jdir / "output.mp4"
            out_file.write_bytes(mp4_bytes)

            d1 = DestinationDelivery(
                tenant_id=t1_id,
                destination_id=s3_dest_id,
                job_id=job.id,
                source_file="output.mp4",
                status="pending",
            )
            d2 = DestinationDelivery(
                tenant_id=t1_id,
                destination_id=r2_dest_id,
                job_id=job.id,
                source_file="output.mp4",
                remote_key="custom/final.mp4",
                status="pending",
            )
            db.add_all([d1, d2])
            db.flush()

            execute_delivery(db, settings, d1, out_file)
            execute_delivery(db, settings, d2, out_file, explicit_path="custom/final.mp4")
            db.commit()
            d1_id, d2_id = d1.id, d2.id

        # Verify objects exist in moto buckets with exact bytes.
        s3_obj = s3.get_object(Bucket="tenant-s3-bucket", Key=f"videos/renders/{job.id}/output.mp4")
        assert s3_obj["Body"].read() == mp4_bytes
        r2_obj = s3.get_object(Bucket="tenant-r2-bucket", Key="renders/custom/final.mp4")
        assert r2_obj["Body"].read() == mp4_bytes

        # Verify durable receipts via HTTP API.
        rec1 = client.get(f"/v1/destinations/deliveries/{d1_id}").json()
        assert rec1["status"] == "delivered"
        assert rec1["attempts"] == 1
        assert rec1["receipt"]["sha256"] == expected_sha
        assert rec1["receipt"]["bytes_sent"] == len(mp4_bytes)
        assert rec1["receipt"]["etag"]

        rec2 = client.get(f"/v1/destinations/deliveries/{d2_id}").json()
        assert rec2["status"] == "delivered"
        assert rec2["remote_key"] == "renders/custom/final.mp4"
        assert rec2["receipt"]["sha256"] == expected_sha


def test_signed_http_push_retries_transient_5xx_and_records_receipt(dest_env, monkeypatch):
    client, SessionLocal, _active, t1_id, _t2, _tmp = dest_env
    settings = get_settings()
    signing_secret = "dstsec_verify_hmac_12345"
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42signed-http-push-payload"
    attempts_seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        attempts_seen.append({"headers": dict(request.headers), "body": body})
        if len(attempts_seen) == 1:
            return httpx.Response(503, text="upstream temporarily unavailable")
        return httpx.Response(201, headers={"ETag": '"push-etag-99"'}, json={"received": True})

    monkeypatch.setattr(dest_mod, "_http_transport", httpx.MockTransport(handler))

    r = client.post(
        "/v1/destinations",
        json={
            "name": "signed-push",
            "kind": "http_push",
            "config": {"url": "https://hooks.example.com/renders", "method": "PUT"},
            "credentials": {"signing_secret": signing_secret},
        },
    )
    assert r.status_code == 201
    dest_id = uuid.UUID(r.json()["id"])

    with SessionLocal() as db:
        job = Job(tenant_id=t1_id, topic="Push Retry Test", kind=TIMELINE_RENDER_KIND, status=JobStatus.SUCCEEDED)
        db.add(job)
        db.flush()
        jdir = job_dir(settings.data_dir, t1_id, job.id)
        jdir.mkdir(parents=True, exist_ok=True)
        out_file = jdir / "output.mp4"
        out_file.write_bytes(mp4_bytes)

        delivery = DestinationDelivery(
            tenant_id=t1_id,
            destination_id=dest_id,
            job_id=job.id,
            source_file="output.mp4",
            status="pending",
        )
        db.add(delivery)
        db.flush()

        # First attempt hits 503 -> stays pending with backoff scheduled.
        execute_delivery(db, settings, delivery, out_file)
        db.commit()
        delivery_id = delivery.id
        assert delivery.status == "pending"
        assert delivery.attempts == 1
        assert delivery.last_status_code == 503
        assert delivery.next_attempt_at > datetime.now(UTC)

    # Trigger retry via HTTP API -> second attempt succeeds with 201!
    retry_resp = client.post(f"/v1/destinations/deliveries/{delivery_id}/retry")
    assert retry_resp.status_code == 200, retry_resp.text
    rec = retry_resp.json()
    assert rec["status"] == "delivered"
    assert rec["attempts"] == 2
    assert rec["last_status_code"] == 201
    assert rec["receipt"]["etag"] == "push-etag-99"
    assert rec["receipt"]["sha256"] == hashlib.sha256(mp4_bytes).hexdigest()

    # Verify HMAC signature on the delivered request.
    hdrs = {k.lower(): v for k, v in attempts_seen[1]["headers"].items()}
    assert hdrs["x-vs-delivery"] == str(delivery_id)
    assert hdrs["x-vs-sha256"] == hashlib.sha256(mp4_bytes).hexdigest()
    sig_header = hdrs["x-vs-signature"]
    ts_part, v1_part = sig_header.split(",", 1)
    ts_int = int(ts_part.split("=", 1)[1])
    expected_sig = sign_http_push(signing_secret, ts_int, mp4_bytes)
    assert hmac.compare_digest(sig_header, expected_sig)

    # Retrying an already delivered receipt returns 409.
    again = client.post(f"/v1/destinations/deliveries/{delivery_id}/retry")
    assert again.status_code == 409


def test_gcs_azure_mux_and_vimeo_mocked_deliveries(dest_env, monkeypatch):
    client, SessionLocal, _active, t1_id, _t2, tmp_path = dest_env
    settings = get_settings()
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"\x00\x00\x00\x18ftypmp42multi-provider-bytes")

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        if "storage.googleapis.com" in host:
            return httpx.Response(200, headers={"ETag": '"gcs-1"'}, json={"generation": "42"})
        if "blob.core.windows.net" in host:
            assert request.headers.get("x-ms-blob-type") == "BlockBlob"
            return httpx.Response(201, headers={"ETag": '"az-1"', "x-ms-request-id": "req-az-1"})
        if host == "api.mux.com":
            return httpx.Response(201, json={"data": {"id": "mux-up-1", "url": "https://storage.mux.com/put-here"}})
        if host == "storage.mux.com":
            return httpx.Response(200)
        if host == "api.vimeo.com":
            return httpx.Response(
                201,
                json={
                    "uri": "/videos/999",
                    "link": "https://vimeo.com/999",
                    "upload": {"upload_link": "https://upload.vimeo.com/put-999"},
                },
            )
        if host == "upload.vimeo.com":
            return httpx.Response(200)
        return httpx.Response(404)

    monkeypatch.setattr(dest_mod, "_http_transport", httpx.MockTransport(handler))

    specs = [
        ("dest-gcs", "gcs", {"bucket": "gcs-bucket"}, {"bearer_token": "ya29.fake"}),
        (
            "dest-azure",
            "azure_blob",
            {"account_name": "myacct", "container": "videos"},
            {"sas_token": "sv=2022&sig=abc"},
        ),
        ("dest-mux", "mux", {"playback_policy": "public"}, {"token_id": "tid", "token_secret": "tsec"}),
        ("dest-vimeo", "vimeo", {"privacy": "unlisted"}, {"access_token": "vim-tok"}),
    ]
    for name, kind, cfg, creds in specs:
        r = client.post("/v1/destinations", json={"name": name, "kind": kind, "config": cfg, "credentials": creds})
        assert r.status_code == 201, r.text
        did = uuid.UUID(r.json()["id"])
        with SessionLocal() as db:
            dest = db.get(TenantDestination, did)
            assert dest is not None
            opened = open_credentials(settings.signing_secret, t1_id, dest.credentials_sealed)
            outcome = push_file_to_destination(
                dest,
                opened,
                video_file,
                delivery_id=uuid.uuid4(),
                job_id=uuid.uuid4(),
                filename="output.mp4",
            )
            assert outcome.ok is True, f"{kind} failed: {outcome}"


# ------------------------------------------------------------------ Cross-tenant 404 isolation


def test_destinations_and_deliveries_cross_tenant_404_isolation(dest_env):
    client, SessionLocal, active, t1_id, t2_id, _tmp = dest_env

    # Tenant 1 creates a destination and a delivery row.
    r = client.post(
        "/v1/destinations",
        json={
            "name": "t1-hook",
            "kind": "http_push",
            "config": {"url": "https://hooks.example.com/t1"},
            "credentials": {"signing_secret": "t1_secret_xyz"},
        },
    )
    assert r.status_code == 201
    dest_id = r.json()["id"]

    with SessionLocal() as db:
        job = Job(tenant_id=t1_id, topic="T1 Job", kind=TIMELINE_RENDER_KIND, status=JobStatus.SUCCEEDED)
        db.add(job)
        db.flush()
        delivery = DestinationDelivery(
            tenant_id=t1_id,
            destination_id=uuid.UUID(dest_id),
            job_id=job.id,
            source_file="output.mp4",
            status="pending",
        )
        db.add(delivery)
        db.commit()
        delivery_id = str(delivery.id)

    # Switch to Tenant 2 -> every Tenant 1 resource must answer 404 (and list is empty).
    active["id"] = t2_id
    assert client.get("/v1/destinations").json() == []
    assert client.get(f"/v1/destinations/{dest_id}").status_code == 404
    assert client.patch(f"/v1/destinations/{dest_id}", json={"enabled": False}).status_code == 404
    assert client.delete(f"/v1/destinations/{dest_id}").status_code == 404
    assert client.get(f"/v1/destinations/{dest_id}/deliveries").status_code == 404
    assert client.get(f"/v1/destinations/deliveries/{delivery_id}").status_code == 404
    assert client.post(f"/v1/destinations/deliveries/{delivery_id}/retry").status_code == 404


# ------------------------------------------------------------------ RenderSpec.output.destinations[] validation


def test_render_spec_output_destinations_validation_and_tenant_isolation(dest_env):
    client, SessionLocal, active, t1_id, t2_id, tmp_path = dest_env
    r = client.post(
        "/v1/destinations",
        json={
            "name": "render-s3",
            "kind": "s3",
            "config": {"bucket": "my-renders-bucket", "region": "us-east-1"},
            "credentials": {"access_key_id": "AKIA_X", "secret_access_key": "SEC_X"},
        },
    )
    assert r.status_code == 201
    dest_id = r.json()["id"]

    spec_payload = {
        "schema_version": "1",
        "name": "With Destination",
        "output": {
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "format": "mp4",
            "destinations": [{"destination_id": dest_id, "path": "final/demo.mp4"}],
        },
        "tracks": [
            {
                "id": "v1",
                "kind": "video",
                "clips": [{"kind": "image", "solid_color": "#112233", "start_ms": 0, "in_ms": 0, "out_ms": 1500}],
            }
        ],
    }

    with SessionLocal() as db:
        parsed, res_t1 = validate_spec_payload(spec_payload, db=db, tenant_id=t1_id, data_dir=tmp_path)
        assert parsed is not None and res_t1.valid is True
        assert len(parsed.output.destinations) == 1
        assert parsed.output.destinations[0].path == "final/demo.mp4"

        # Tenant 2 referencing Tenant 1's destination fails with destination_not_found -> 404 on POST /v1/renders.
        _, res_t2 = validate_spec_payload(spec_payload, db=db, tenant_id=t2_id, data_dir=tmp_path)
        assert res_t2.valid is False
        assert any(i.code == "destination_not_found" for i in res_t2.errors)

    active["id"] = t2_id
    post_resp = client.post("/v1/renders", json=spec_payload)
    assert post_resp.status_code == 404


# ------------------------------------------------------------------ Alembic migration upgrade/downgrade


def test_destinations_migration_upgrade_and_downgrade():
    import importlib.util

    mig_path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "destinations_01.py"
    spec = importlib.util.spec_from_file_location("destinations_01", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[Tenant.__table__, Upload.__table__, Job.__table__])
    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
            tables = set(inspect(conn).get_table_names())
            assert {"serve_assets", "tenant_destinations", "destination_deliveries"} <= tables
            mod.downgrade()
            after = set(inspect(conn).get_table_names())
            assert not ({"serve_assets", "tenant_destinations", "destination_deliveries"} & after)
