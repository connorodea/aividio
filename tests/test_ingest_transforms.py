"""Tests for Ingest Transforms (`POST /v1/ingest/transforms`):
CFR proxy transcode, WAV audio extraction, thumbnails, contact-sheet sprites,
public HTTPS fetch, SSRF/redirect rejection (HTTP 422), and cross-tenant 404 isolation."""

from __future__ import annotations

import socket
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from video_studio import ingest_transforms as it_mod
from video_studio.api import app, current_tenant
from video_studio.config import get_settings
from video_studio.db import (
    Base,
    DestinationDelivery,
    Job,
    ServeAsset,
    Tenant,
    TenantDestination,
    Upload,
    UploadStatus,
    get_session,
)
from video_studio.ingest import ffprobe, source_path
from video_studio.providers import netguard
from video_studio.render import _ffmpeg


def _make_sample_mp4(dest: Path, *, duration_s: float = 2.0, width: int = 640, height: int = 360) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration_s}:size={width}x{height}:rate=24",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration_s}:sample_rate=44100",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        "-f",
        "mp4",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return dest


def _fake_dns(mapping: dict[str, list[str]]):
    def _resolve(host: str, port: int, proto: int = 0):
        if host in mapping:
            return [
                (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, proto, "", (ip, port))
                for ip in mapping[host]
            ]
        import ipaddress

        try:
            ip_obj = ipaddress.ip_address(host)
            fam = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
            return [(fam, socket.SOCK_STREAM, proto, "", (str(ip_obj), port))]
        except ValueError:
            raise socket.gaierror(f"unmapped host {host}") from None

    return _resolve


@pytest.fixture
def ingest_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("VS_SIGNING_SECRET", "s" * 40)
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "http://testserver")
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
    monkeypatch.setattr(
        netguard,
        "_resolve",
        _fake_dns(
            {
                "media.example.com": ["93.184.216.34"],
                "private.internal": ["10.1.2.3"],
                "localhost": ["127.0.0.1"],
            }
        ),
    )

    try:
        with TestClient(app) as client:
            yield client, SessionLocal, active, t1_id, t2_id, tmp_path
    finally:
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        monkeypatch.setattr(it_mod, "_fetch_transport", None)
        get_settings.cache_clear()


def test_ingest_transforms_from_upload_produces_cfr_proxy_wav_thumbnail_and_sprite(ingest_env):
    client, SessionLocal, active, t1_id, t2_id, tmp_path = ingest_env
    settings = get_settings()

    with SessionLocal() as db:
        up = Upload(
            tenant_id=t1_id,
            filename="sample_clip.mp4",
            size_bytes=1024,
            received_bytes=1024,
            status=UploadStatus.READY,
            container="mov",
            duration_ms=2000,
            width=640,
            height=360,
            has_audio=True,
        )
        db.add(up)
        db.commit()
        upload_id = up.id

    src_file = source_path(settings.data_dir, t1_id, upload_id)
    _make_sample_mp4(src_file, duration_s=2.0, width=640, height=360)

    resp = client.post(
        "/v1/ingest/transforms",
        json={
            "upload_id": str(upload_id),
            "retention_ttl_s": 3600,
            "transforms": [
                {"kind": "cfr_proxy", "fps": 30, "max_width": 480, "max_height": 360},
                {"kind": "extract_audio", "sample_rate": 16000, "channels": 1},
                {"kind": "thumbnail", "at_s": 0.5, "width": 320, "format": "png"},
                {"kind": "contact_sheet", "columns": 2, "rows": 2, "tile_width": 160, "format": "jpg"},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["source"]["upload_id"] == str(upload_id)
    assert data["source"]["has_video"] is True and data["source"]["has_audio"] is True
    assert len(data["assets"]) == 4

    by_kind = {a["kind"]: a for a in data["assets"]}
    assert set(by_kind) == {"cfr_proxy", "audio", "thumbnail", "contact_sheet"}

    # 1. CFR proxy verified via signed serve media download + ffprobe.
    proxy = by_kind["cfr_proxy"]
    assert proxy["video_codec"] == "h264"
    assert proxy["fps"] == 30.0
    assert proxy["width"] % 2 == 0 and proxy["height"] % 2 == 0
    assert proxy["retention_ttl_s"] == 3600 and proxy["expires_at"] is not None
    dl_proxy = client.get(proxy["signed_url"])
    assert dl_proxy.status_code == 200
    proxy_tmp = tmp_path / "dl_proxy.mp4"
    proxy_tmp.write_bytes(dl_proxy.content)
    info = ffprobe(proxy_tmp)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v_stream["codec_name"] == "h264"
    assert v_stream["pix_fmt"] == "yuv420p"

    # 2. Extracted WAV verified via ffprobe.
    audio = by_kind["audio"]
    assert audio["audio_codec"] == "pcm_s16le"
    dl_wav = client.get(audio["signed_url"])
    assert dl_wav.status_code == 200
    wav_tmp = tmp_path / "dl_audio.wav"
    wav_tmp.write_bytes(dl_wav.content)
    wav_info = ffprobe(wav_tmp)
    a_stream = next(s for s in wav_info["streams"] if s["codec_type"] == "audio")
    assert a_stream["codec_name"] == "pcm_s16le"
    assert int(a_stream["sample_rate"]) == 16000
    assert int(a_stream["channels"]) == 1

    # 3. Thumbnail PNG verified via PIL.
    thumb = by_kind["thumbnail"]
    assert thumb["width"] == 320
    dl_thumb = client.get(thumb["signed_url"])
    assert dl_thumb.status_code == 200
    thumb_tmp = tmp_path / "dl_thumb.png"
    thumb_tmp.write_bytes(dl_thumb.content)
    with Image.open(thumb_tmp) as im:
        assert im.width == 320

    # 4. Contact-sheet sprite verified via PIL (2 cols * 160px = 320px wide) + metadata.
    sprite = by_kind["contact_sheet"]
    assert sprite["width"] == 320
    assert sprite["meta"]["columns"] == 2 and sprite["meta"]["rows"] == 2
    assert len(sprite["meta"]["timestamps_s"]) == 4

    # Cross-tenant upload_id must return 404.
    active["id"] = t2_id
    r_other = client.post(
        "/v1/ingest/transforms",
        json={"upload_id": str(upload_id), "transforms": [{"kind": "thumbnail"}]},
    )
    assert r_other.status_code == 404


def test_ingest_transform_from_public_https_url_and_ssrf_rejections(ingest_env, monkeypatch):
    client, _sl, _active, _t1, _t2, tmp_path = ingest_env
    sample = _make_sample_mp4(tmp_path / "remote.mp4", duration_s=1.5, width=320, height=240)
    sample_bytes = sample.read_bytes()

    # 1. Public HTTPS URL succeeds via netguard-checked transport.
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("host") == "media.example.com"
        return httpx.Response(200, content=sample_bytes, headers={"content-length": str(len(sample_bytes))})

    monkeypatch.setattr(it_mod, "_fetch_transport", httpx.MockTransport(ok_handler))
    ok = client.post(
        "/v1/ingest/transforms",
        json={
            "url": "https://media.example.com/clips/remote.mp4",
            "transforms": [{"kind": "thumbnail", "at_s": 0.2}],
        },
    )
    assert ok.status_code == 201, ok.text
    assert len(ok.json()["assets"]) == 1

    # 2. Direct SSRF URLs are rejected with HTTP 422.
    for bad_url in (
        "file:///etc/passwd",
        "http://media.example.com/clips/remote.mp4",
        "https://127.0.0.1/clips/remote.mp4",
        "https://169.254.169.254/latest/meta-data",
        "https://private.internal/video.mp4",
        "https://user:pass@media.example.com/remote.mp4",
    ):
        resp = client.post(
            "/v1/ingest/transforms",
            json={"url": bad_url, "transforms": [{"kind": "thumbnail"}]},
        )
        assert resp.status_code == 422, f"expected 422 for {bad_url}, got {resp.status_code}: {resp.text}"

    # 3. Redirect from public HTTPS URL -> private IP is rejected with HTTP 422 and never followed.
    hops: list[str] = []

    def evil_redirect(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/admin/secret.mp4"})

    monkeypatch.setattr(it_mod, "_fetch_transport", httpx.MockTransport(evil_redirect))
    redir_resp = client.post(
        "/v1/ingest/transforms",
        json={"url": "https://media.example.com/redirect-me", "transforms": [{"kind": "thumbnail"}]},
    )
    assert redir_resp.status_code == 422
    assert len(hops) == 1
    assert "127.0.0.1" not in hops[0]
