"""HTTP + DB integration tests for Google Drive folder automation (VS-09-004).

Covers:
- PKCE S256 OAuth authorize URL locked strictly to `drive.file` scope (positive + negative)
- Connection CRUD with encrypted tokens at rest, secret-free responses, and optional tokeninfo scope verification
- Folder watch CRUD with same-folder rejection, template/voice validation, and plan derivation from tenant DB row
- Strict 404 cross-tenant isolation across every connection, watch, sync, item, and writeback endpoint
- End-to-end real-media sync & writeback using a real ffmpeg-generated 9:16 1080x1920 MP4 (with audio, ffprobe-verified)
  served through a mocked Google Drive v3 HTTP transport -> TenantMediaLibrary cataloging + Upload + Job creation ->
  explicit approval gate (`approved=true`) -> multipart upload back to `output_folder_id` with `studio_generated="true"`
  and exact SHA-256 verification.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import sqlite3
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from video_studio import gdrive_automation as ga
from video_studio import media_library as ml
from video_studio import storage
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus, session_scope
from video_studio.proc import run_bounded
from video_studio.providers import netguard

pytestmark = pytest.mark.db


def _fake_public_dns(host: str, port: int, proto: int = 0):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("142.250.80.10", port))]


def _make_real_vertical_mp4(dest: Path) -> bytes:
    """Generate a real playable 9:16 (1080x1920) H.264/AAC MP4 with audio and verify via ffprobe."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe required for real-media integration test")

    gen_res = run_bounded(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x112244:s=1080x1920:d=1.2:r=30",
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
        timeout=30,
        max_stdout_bytes=1024 * 1024,
        text=True,
    )
    assert gen_res.returncode == 0, gen_res.stderr
    probe_res = run_bounded(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(dest),
        ],
        timeout=15,
        max_stdout_bytes=512 * 1024,
        text=True,
    )
    assert probe_res.returncode == 0, probe_res.stderr
    info = json.loads(probe_res.stdout)
    streams = info["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    assert int(video["width"]) == 1080
    assert int(video["height"]) == 1920
    assert float(info["format"]["duration"]) >= 0.8
    assert audio["codec_name"] == "aac"
    return dest.read_bytes()


def _parse_multipart_related(req: httpx.Request) -> tuple[dict[str, Any], bytes]:
    ct = req.headers.get("content-type", "")
    assert "multipart/related" in ct
    boundary = ct.split("boundary=", 1)[1].strip().strip('"').encode("ascii")
    parts = req.content.split(b"--" + boundary)
    meta_part = parts[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
    media_part = parts[2].split(b"\r\n\r\n", 1)[1]
    if media_part.endswith(b"\r\n"):
        media_part = media_part[:-2]
    return json.loads(meta_part.decode("utf-8")), media_part


@pytest.fixture(autouse=True)
def _no_enqueue_and_public_dns(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    enqueued: list[str] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: enqueued.append(str(job_id)))
    monkeypatch.setattr(netguard.socket, "getaddrinfo", _fake_public_dns)
    return enqueued


def test_gdrive_requires_auth(client) -> None:
    for method, path in [
        ("GET", "/v1/gdrive/connections"),
        ("GET", "/v1/gdrive/watches"),
        ("GET", "/v1/gdrive/items"),
        ("POST", "/v1/gdrive/connections"),
        ("POST", "/v1/gdrive/watches"),
    ]:
        resp = client.request(method, path)
        assert resp.status_code == 401


def test_oauth_authorize_url_and_scope_enforcement(client, make_tenant) -> None:
    _, auth = make_tenant(f"gd-oauth-{uuid.uuid4().hex[:8]}")

    ok = client.post(
        "/v1/gdrive/oauth/authorize-url",
        headers=auth,
        json={
            "client_id": "client-123.apps.googleusercontent.com",
            "redirect_uri": "https://studio.example.com/v1/gdrive/callback",
            "state": "csrf-state-1234",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        },
    )
    assert ok.status_code == 200, ok.text
    payload = ok.json()
    assert payload["scopes"] == [ga.ALLOWED_DRIVE_SCOPE]
    query = parse_qs(urlsplit(payload["authorize_url"]).query)
    assert query["scope"] == [ga.ALLOWED_DRIVE_SCOPE]
    assert query["code_challenge_method"] == ["S256"]
    assert query["include_granted_scopes"] == ["false"]

    # Negative: broad Drive scope rejected with 422
    bad_scope = client.post(
        "/v1/gdrive/oauth/authorize-url",
        headers=auth,
        json={
            "client_id": "client-123.apps.googleusercontent.com",
            "redirect_uri": "https://studio.example.com/v1/gdrive/callback",
            "state": "csrf-state-1234",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "scopes": ["https://www.googleapis.com/auth/drive"],
        },
    )
    assert bad_scope.status_code == 422

    # Negative: non-HTTPS redirect rejected with 422
    bad_uri = client.post(
        "/v1/gdrive/oauth/authorize-url",
        headers=auth,
        json={
            "client_id": "client-123.apps.googleusercontent.com",
            "redirect_uri": "http://studio.example.com/callback",
            "state": "csrf-state-1234",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        },
    )
    assert bad_uri.status_code == 422


def test_connections_watches_validation_and_remote_scope_verification(
    client, make_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, auth = make_tenant(f"gd-crud-{uuid.uuid4().hex[:8]}", plan="pro")

    def _tokeninfo_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com" and req.url.path == "/tokeninfo":
            auth_hdr = req.headers.get("Authorization", "")
            if "broad_tok" in auth_hdr:
                return httpx.Response(
                    200,
                    json={"scope": f"{ga.ALLOWED_DRIVE_SCOPE} https://www.googleapis.com/auth/drive.readonly"},
                )
            return httpx.Response(200, json={"scope": ga.ALLOWED_DRIVE_SCOPE})
        return httpx.Response(404)

    monkeypatch.setattr(
        "video_studio.gdrive_api._drive_client",
        lambda: ga.GoogleDriveFileClient(transport=httpx.MockTransport(_tokeninfo_handler)),
    )

    # Negative: broad scope rejected locally
    bad_local = client.post(
        "/v1/gdrive/connections",
        headers=auth,
        json={
            "access_token": "ya29.local_broad_secret",
            "granted_scopes": ["https://www.googleapis.com/auth/drive.readonly"],
        },
    )
    assert bad_local.status_code == 422
    assert "ya29.local_broad_secret" not in bad_local.text

    # Negative: broad scope detected by live tokeninfo check
    bad_remote = client.post(
        "/v1/gdrive/connections",
        headers=auth,
        json={
            "access_token": "ya29.broad_tok_secret",
            "granted_scopes": [ga.ALLOWED_DRIVE_SCOPE],
            "verify_remote_scopes": True,
        },
    )
    assert bad_remote.status_code == 422
    assert "ya29.broad_tok_secret" not in bad_remote.text

    # Positive: save valid drive.file connection
    saved = client.post(
        "/v1/gdrive/connections",
        headers=auth,
        json={
            "access_token": "ya29.good_tok_alpha",
            "refresh_token": "1//good_refresh_alpha",
            "granted_scopes": [ga.ALLOWED_DRIVE_SCOPE],
            "account_email": "creator@example.com",
            "verify_remote_scopes": True,
        },
    )
    assert saved.status_code == 201, saved.text
    conn = saved.json()
    conn_id = conn["connection_id"]
    assert conn["granted_scopes"] == [ga.ALLOWED_DRIVE_SCOPE]
    assert conn["has_refresh_token"] is True
    assert "ya29.good_tok_alpha" not in saved.text
    assert "1//good_refresh_alpha" not in saved.text

    # Verify tokens are AES-256-GCM encrypted at rest in SQLite
    db_file = get_settings().data_dir / "gdrive_automation.sqlite3"
    with sqlite3.connect(str(db_file)) as raw_db:
        row = raw_db.execute(
            "SELECT access_token, refresh_token FROM drive_connections WHERE connection_id = ?",
            (conn_id,),
        ).fetchone()
        assert row is not None
        assert row[0].startswith("v1:") and "ya29.good_tok_alpha" not in row[0]
        assert row[1].startswith("v1:") and "1//good_refresh_alpha" not in row[1]

    # Rotate token
    rotated = client.patch(
        f"/v1/gdrive/connections/{conn_id}",
        headers=auth,
        json={"access_token": "ya29.good_tok_beta", "granted_scopes": [ga.ALLOWED_DRIVE_SCOPE]},
    )
    assert rotated.status_code == 200, rotated.text
    assert "ya29.good_tok_beta" not in rotated.text

    # Negative: same input & output folder rejected (422)
    same_folder = client.post(
        "/v1/gdrive/watches",
        headers=auth,
        json={
            "connection_id": conn_id,
            "name": "Loop Watch",
            "input_folder_id": "folder_same_123",
            "output_folder_id": "folder_same_123",
        },
    )
    assert same_folder.status_code == 422

    # Positive: create watch derives tenant's real plan ("pro")
    w_resp = client.post(
        "/v1/gdrive/watches",
        headers=auth,
        json={
            "connection_id": conn_id,
            "name": "Podcast Intake",
            "input_folder_id": "folder_in_100",
            "output_folder_id": "folder_out_200",
            "template": "bold",
            "clips_count": 2,
        },
    )
    assert w_resp.status_code == 201, w_resp.text
    watch = w_resp.json()
    assert watch["plan_name"] == "pro"
    assert watch["paused"] is False

    # Update watch (pause + rename) and negative empty PATCH
    assert client.patch(f"/v1/gdrive/watches/{watch['watch_id']}", headers=auth, json={}).status_code == 422
    patched = client.patch(
        f"/v1/gdrive/watches/{watch['watch_id']}",
        headers=auth,
        json={"name": "Podcast Intake v2", "paused": True},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Podcast Intake v2"
    assert patched.json()["paused"] is True

    # Delete watch & connection
    assert client.delete(f"/v1/gdrive/watches/{watch['watch_id']}", headers=auth).status_code == 200
    assert client.get(f"/v1/gdrive/watches/{watch['watch_id']}", headers=auth).status_code == 404
    assert client.delete(f"/v1/gdrive/connections/{conn_id}", headers=auth).status_code == 200
    assert client.get(f"/v1/gdrive/connections/{conn_id}", headers=auth).status_code == 404


def test_end_to_end_real_media_sync_writeback_and_strict_404_tenant_isolation(
    client, make_tenant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a_id, auth_a = make_tenant(f"gd-e2e-a-{uuid.uuid4().hex[:8]}", plan="business")
    _, auth_b = make_tenant(f"gd-e2e-b-{uuid.uuid4().hex[:8]}", plan="business")

    # Build a real 9:16 1080x1920 H.264/AAC MP4 with audio (verified via ffprobe)
    source_mp4_path = tmp_path / "source_clip.mp4"
    source_mp4_bytes = _make_real_vertical_mp4(source_mp4_path)
    source_md5 = hashlib.md5(source_mp4_bytes, usedforsecurity=False).hexdigest()

    rendered_mp4_path = tmp_path / "rendered_output.mp4"
    rendered_mp4_bytes = _make_real_vertical_mp4(rendered_mp4_path)
    rendered_sha256 = hashlib.sha256(rendered_mp4_bytes).hexdigest()
    srt_text = "1\n00:00:00,000 --> 00:00:01,100\nGoogle Drive automation works.\n"

    uploaded_records: list[dict[str, Any]] = []

    def _drive_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("Authorization") == "Bearer ya29.tenant_a_drive_file_tok"
        if req.url.host == "oauth2.googleapis.com" and req.url.path == "/tokeninfo":
            return httpx.Response(200, json={"scope": ga.ALLOWED_DRIVE_SCOPE})
        if req.method == "GET" and req.url.path == "/drive/v3/files":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "drv_src_vid_001",
                            "name": "interview_raw.mp4",
                            "mimeType": "video/mp4",
                            "size": str(len(source_mp4_bytes)),
                            "md5Checksum": source_md5,
                            "modifiedTime": "2026-12-13T10:00:00Z",
                            "version": "1",
                        },
                        {
                            "id": "drv_loop_echo_002",
                            "name": "already_rendered.mp4",
                            "mimeType": "video/mp4",
                            "size": str(len(source_mp4_bytes)),
                            "md5Checksum": source_md5,
                            "appProperties": {"studio_generated": "true"},
                        },
                    ]
                },
            )
        if req.method == "GET" and req.url.path == "/drive/v3/files/drv_src_vid_001":
            return httpx.Response(
                200,
                content=source_mp4_bytes,
                headers={"Content-Length": str(len(source_mp4_bytes))},
            )
        if req.method == "POST" and req.url.path == "/upload/drive/v3/files":
            meta, media = _parse_multipart_related(req)
            file_id = f"drv_out_{len(uploaded_records) + 1:03d}"
            uploaded_records.append({"id": file_id, "meta": meta, "bytes": media})
            return httpx.Response(
                200,
                json={
                    "id": file_id,
                    "name": meta["name"],
                    "mimeType": meta["mimeType"],
                    "size": str(len(media)),
                    "md5Checksum": hashlib.md5(media, usedforsecurity=False).hexdigest(),
                    "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
                    "appProperties": meta["appProperties"],
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    monkeypatch.setattr(
        "video_studio.gdrive_api._drive_client",
        lambda: ga.GoogleDriveFileClient(transport=httpx.MockTransport(_drive_handler)),
    )

    # 1. Tenant A connects Google Drive (drive.file scope only) & creates a folder watch
    conn_resp = client.post(
        "/v1/gdrive/connections",
        headers=auth_a,
        json={
            "access_token": "ya29.tenant_a_drive_file_tok",
            "granted_scopes": [ga.ALLOWED_DRIVE_SCOPE],
            "account_email": "alpha@example.com",
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    conn_id = conn_resp.json()["connection_id"]

    watch_resp = client.post(
        "/v1/gdrive/watches",
        headers=auth_a,
        json={
            "connection_id": conn_id,
            "name": "Alpha Shorts Dropzone",
            "input_folder_id": "folder_alpha_in",
            "output_folder_id": "folder_alpha_out",
            "template": "bold",
            "clips_count": 3,
        },
    )
    assert watch_resp.status_code == 201, watch_resp.text
    watch_id = watch_resp.json()["watch_id"]

    # Negative: sync refused if rights_attested=False
    unattested = client.post(
        f"/v1/gdrive/watches/{watch_id}/sync",
        headers=auth_a,
        json={"rights_attested": False},
    )
    assert unattested.status_code == 422

    # 2. First sync discovers 1 real video (skipping studio_generated=true), catalogs it, and creates 1 Job
    sync1 = client.post(
        f"/v1/gdrive/watches/{watch_id}/sync",
        headers=auth_a,
        json={"verify_remote_scopes": True, "rights_attested": True},
    )
    assert sync1.status_code == 200, sync1.text
    s1 = sync1.json()
    assert s1["skipped_paused"] is False
    assert s1["discovered_count"] == 1
    assert s1["downloaded_count"] == 1
    assert s1["jobs_created_count"] == 1, [
        it.get("error_message") for it in client.get("/v1/gdrive/items", headers=auth_a).json()
    ]
    assert s1["duplicates_skipped"] == 0
    assert s1["failed_count"] == 0
    assert len(s1["created_job_ids"]) == 1
    created_job_id = s1["created_job_ids"][0]

    # Verify Postgres Upload + Job + TenantMediaLibrary records were really created
    with session_scope() as db:
        job = db.get(Job, uuid.UUID(created_job_id))
        assert job is not None
        assert str(job.tenant_id) == tenant_a_id
        assert job.status == JobStatus.QUEUED
        assert job.source_upload_id is not None
        upload = db.get(Upload, job.source_upload_id)
        assert upload is not None
        assert upload.status == UploadStatus.READY
        assert upload.width == 1080
        assert upload.height == 1920
        assert upload.has_audio is True
        assert upload.duration_ms is not None and upload.duration_ms >= 800
        media_id = job.options["gdrive"]["media_id"]

    lib = ml.TenantMediaLibrary(get_settings().data_dir)
    cataloged = lib.get(tenant_a_id, media_id)
    assert cataloged.category == "clip"
    assert cataloged.width == 1080 and cataloged.height == 1920

    # Second sync is idempotent (0 new jobs, 1 duplicate skipped)
    sync2 = client.post(f"/v1/gdrive/watches/{watch_id}/sync", headers=auth_a, json={})
    assert sync2.status_code == 200
    assert sync2.json()["jobs_created_count"] == 0
    assert sync2.json()["duplicates_skipped"] == 1

    items_resp = client.get("/v1/gdrive/items", headers=auth_a, params={"watch_id": watch_id})
    assert items_resp.status_code == 200
    items = items_resp.json()
    assert len(items) == 1
    item_id = items[0]["item_id"]
    assert items[0]["job_id"] == created_job_id
    assert items[0]["state"] == "job_created"

    # 3. Strict 404 cross-tenant isolation on EVERY new resource
    for method, path, kwargs in [
        ("GET", f"/v1/gdrive/connections/{conn_id}", {}),
        (
            "PATCH",
            f"/v1/gdrive/connections/{conn_id}",
            {"json": {"access_token": "ya29.hijack", "granted_scopes": [ga.ALLOWED_DRIVE_SCOPE]}},
        ),
        ("DELETE", f"/v1/gdrive/connections/{conn_id}", {}),
        (
            "POST",
            "/v1/gdrive/watches",
            {
                "json": {
                    "connection_id": conn_id,
                    "input_folder_id": "folder_b_in",
                    "output_folder_id": "folder_b_out",
                }
            },
        ),
        ("GET", f"/v1/gdrive/watches/{watch_id}", {}),
        ("PATCH", f"/v1/gdrive/watches/{watch_id}", {"json": {"paused": True}}),
        ("DELETE", f"/v1/gdrive/watches/{watch_id}", {}),
        ("POST", f"/v1/gdrive/watches/{watch_id}/sync", {"json": {}}),
        ("GET", "/v1/gdrive/items", {"params": {"watch_id": watch_id}}),
        ("GET", f"/v1/gdrive/items/{item_id}", {}),
        ("POST", f"/v1/gdrive/items/{item_id}/writeback", {"json": {"approved": True}}),
    ]:
        resp = client.request(method, path, headers=auth_b, **kwargs)
        assert resp.status_code == 404, f"{method} {path} leaked status {resp.status_code}: {resp.text}"
        assert conn_id not in resp.text and watch_id not in resp.text and item_id not in resp.text

    assert client.get("/v1/gdrive/connections", headers=auth_b).json() == []
    assert client.get("/v1/gdrive/watches", headers=auth_b).json() == []
    assert client.get("/v1/gdrive/items", headers=auth_b).json() == []

    # 4. Writeback checks: 409 before job succeeds; 422 without explicit approval; 200 after approval
    not_ready = client.post(
        f"/v1/gdrive/items/{item_id}/writeback",
        headers=auth_a,
        json={"approved": True},
    )
    assert not_ready.status_code == 409

    # Stage real ffprobe-verified 9:16 output.mp4 + captions.srt and mark job SUCCEEDED
    out_dir = storage.job_dir(get_settings().data_dir, uuid.UUID(tenant_a_id), uuid.UUID(created_job_id))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "output.mp4").write_bytes(rendered_mp4_bytes)
    (out_dir / "captions.srt").write_text(srt_text, encoding="utf-8")
    with session_scope() as db:
        db.get(Job, uuid.UUID(created_job_id)).status = JobStatus.SUCCEEDED

    # Negative: writeback rejected without explicit approval
    unapproved = client.post(
        f"/v1/gdrive/items/{item_id}/writeback",
        headers=auth_a,
        json={"approved": False},
    )
    assert unapproved.status_code == 422

    # Positive: approved writeback uploads output.mp4, captions.srt, and manifest.json to output_folder_id
    wb = client.post(
        f"/v1/gdrive/items/{item_id}/writeback",
        headers=auth_a,
        json={
            "approved": True,
            "include_captions": True,
            "include_manifest_json": True,
            "verify_remote_scopes": True,
        },
    )
    assert wb.status_code == 200, wb.text
    wb_data = wb.json()
    assert wb_data["item_id"] == item_id
    assert wb_data["job_id"] == created_job_id
    assert wb_data["output_drive_file_id"] == "drv_out_001"
    assert wb_data["caption_drive_file_id"] == "drv_out_002"
    assert wb_data["manifest_drive_file_id"] == "drv_out_003"
    assert wb_data["output_sha256"] == rendered_sha256

    assert len(uploaded_records) == 3
    mp4_up, srt_up, manifest_up = uploaded_records
    assert mp4_up["meta"]["parents"] == ["folder_alpha_out"]
    assert mp4_up["meta"]["appProperties"]["studio_generated"] == "true"
    assert mp4_up["meta"]["appProperties"]["job_id"] == created_job_id
    assert mp4_up["bytes"] == rendered_mp4_bytes
    assert srt_up["meta"]["parents"] == ["folder_alpha_out"]
    assert srt_up["bytes"] == srt_text.encode("utf-8")
    manifest_json = json.loads(manifest_up["bytes"].decode("utf-8"))
    assert manifest_json["output_sha256"] == rendered_sha256
    assert manifest_json["source_drive_file_id"] == "drv_src_vid_001"

    # Sync item is now completed
    item_after = client.get(f"/v1/gdrive/items/{item_id}", headers=auth_a)
    assert item_after.status_code == 200
    assert item_after.json()["state"] == "completed"
    assert item_after.json()["output_drive_file_id"] == "drv_out_001"
