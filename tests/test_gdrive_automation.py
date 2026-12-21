"""Tests for Google Drive watched-folder automation (roadmap task 09-004)."""

from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from video_studio.gdrive_automation import (
    ALLOWED_DRIVE_SCOPE,
    DriveApiError,
    DriveAutomationError,
    DriveAutomationNotFoundError,
    DriveFolderAutomationStore,
    DriveJobCreationRequest,
    DriveQuotaExceededError,
    DriveRemoteVideo,
    DriveScopeError,
    GoogleDriveFileClient,
    build_drive_oauth_authorize_url,
    run_folder_watch_cycle,
    scrub_drive_secrets,
    validate_drive_id,
    validate_drive_scopes,
    validate_folder_pair,
    write_completed_job_to_drive,
)
from video_studio.providers import netguard
from video_studio.quotas import MB, PLANS


def _fake_public_dns(host: str, port: int, proto: int = 0):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("142.250.80.10", port))]


@pytest.mark.parametrize(
    "forbidden_scope",
    [
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.metadata",
        "https://www.googleapis.com/auth/drive.metadata.readonly",
        "https://www.googleapis.com/auth/drive.appdata",
        "https://www.googleapis.com/auth/drive.scripts",
        "https://www.googleapis.com/auth/drive.photos.readonly",
    ],
)
def test_least_privilege_drive_file_scope_rejects_broader_scopes(
    tmp_path: Path,
    forbidden_scope: str,
) -> None:
    assert validate_drive_scopes([ALLOWED_DRIVE_SCOPE]) == (ALLOWED_DRIVE_SCOPE,)
    assert validate_drive_scopes(f"{ALLOWED_DRIVE_SCOPE} openid email") == (
        ALLOWED_DRIVE_SCOPE,
        "openid",
        "email",
    )

    with pytest.raises(DriveScopeError) as exc_only_broad:
        validate_drive_scopes([forbidden_scope])
    assert exc_only_broad.value.status_code == 422

    with pytest.raises(DriveScopeError) as exc_mixed:
        validate_drive_scopes([ALLOWED_DRIVE_SCOPE, forbidden_scope])
    assert exc_mixed.value.status_code == 422

    with pytest.raises(DriveScopeError):
        build_drive_oauth_authorize_url(
            client_id="client-123.apps.googleusercontent.com",
            redirect_uri="https://studio.example.com/v1/integrations/gdrive/callback",
            state="csrf-state-token-001",
            code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            scopes=[ALLOWED_DRIVE_SCOPE, forbidden_scope],
        )

    store = DriveFolderAutomationStore(tmp_path / "automation.sqlite3")
    with pytest.raises(DriveScopeError):
        store.save_connection(
            tenant_id="tenant_alpha",
            access_token="ya29.valid_token_alpha",
            granted_scopes=[ALLOWED_DRIVE_SCOPE, forbidden_scope],
        )


def test_oauth_authorize_url_enforces_pkce_https_and_no_incremental_scope_merge() -> None:
    url = build_drive_oauth_authorize_url(
        client_id="client-123.apps.googleusercontent.com",
        redirect_uri="https://studio.example.com/v1/integrations/gdrive/callback",
        state="csrf-state-token-001",
        code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    )
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "accounts.google.com"
    query = parse_qs(parts.query)
    assert query["scope"] == [ALLOWED_DRIVE_SCOPE]
    assert query["code_challenge_method"] == ["S256"]
    assert query["include_granted_scopes"] == ["false"]
    assert query["response_type"] == ["code"]

    with pytest.raises(DriveAutomationError) as exc_http:
        build_drive_oauth_authorize_url(
            client_id="client-123",
            redirect_uri="http://studio.example.com/callback",
            state="csrf-state-token-001",
            code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        )
    assert exc_http.value.status_code == 422

    with pytest.raises(DriveScopeError):
        build_drive_oauth_authorize_url(
            client_id="client-123",
            redirect_uri="https://studio.example.com/callback",
            state="csrf-state-token-001",
            code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            scopes=["openid", "email"],
        )


def test_folder_loop_and_query_injection_validation() -> None:
    assert validate_drive_id("1AbCdEfGhIjKlMnOp_99-xyz") == "1AbCdEfGhIjKlMnOp_99-xyz"
    assert validate_folder_pair("folder_in_001", "folder_out_002") == (
        "folder_in_001",
        "folder_out_002",
    )

    with pytest.raises(DriveAutomationError) as exc_same:
        validate_folder_pair("folder_same_123", "folder_same_123")
    assert exc_same.value.status_code == 422

    for injected in [
        "folder' or name contains 'secret",
        "../etc/passwd",
        "folder id with spaces",
        "ab",
        "",
    ]:
        with pytest.raises(DriveAutomationError) as exc_inj:
            validate_drive_id(injected)
        assert exc_inj.value.status_code == 422


@pytest.mark.parametrize(
    "bad_ip",
    [
        "127.0.0.1",
        "169.254.169.254",
        "64:ff9b::7f00:1",
    ],
)
def test_client_blocks_ssrf_private_metadata_and_nat64_addresses(
    monkeypatch: pytest.MonkeyPatch,
    bad_ip: str,
) -> None:
    family = socket.AF_INET6 if ":" in bad_ip else socket.AF_INET

    def _evil_dns(host: str, port: int, proto: int = 0):
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (bad_ip, port))]

    monkeypatch.setattr(netguard, "_resolve", _evil_dns)

    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"files": []})

    client = GoogleDriveFileClient(transport=httpx.MockTransport(_handler))
    with pytest.raises(DriveAutomationError) as exc_info:
        client.list_folder_videos(
            access_token="ya29.secret_access_token",
            input_folder_id="input_folder_123",
        )
    assert exc_info.value.status_code == 422
    assert "ya29.secret_access_token" not in str(exc_info.value)
    assert not called


def test_client_blocks_non_https_untrusted_host_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(netguard, "_resolve", _fake_public_dns)

    def _redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )

    client = GoogleDriveFileClient(transport=httpx.MockTransport(_redirect_handler))
    with pytest.raises(DriveApiError) as exc_redir:
        client.list_folder_videos(
            access_token="ya29.secret_redirect_tok",
            input_folder_id="input_folder_123",
        )
    assert exc_redir.value.status_code == 502
    assert "ya29.secret_redirect_tok" not in str(exc_redir.value)

    with pytest.raises(DriveAutomationError) as exc_http:
        client._guard_url("http://www.googleapis.com/drive/v3/files")
    assert exc_http.value.status_code == 422

    with pytest.raises(DriveAutomationError) as exc_host:
        client._guard_url("https://evil.example.com/drive/v3/files")
    assert exc_host.value.status_code == 422


def test_streaming_download_enforces_max_upload_bytes_and_md5_integrity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(netguard, "_resolve", _fake_public_dns)
    monkeypatch.setitem(
        PLANS,
        "tiny_test_plan",
        PLANS["free"].__class__(
            name="tiny_test_plan",
            monthly_render_seconds=300,
            max_concurrent_jobs=1,
            max_video_seconds=60,
            max_upload_bytes=1024,
            max_upload_seconds=120,
            max_upload_storage_bytes=10 * MB,
        ),
    )

    # 1) Metadata size exceeds plan cap -> rejected before network request.
    network_hit = False

    def _lying_stream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal network_hit
        network_hit = True
        if request.url.path.endswith("/oversize_stream"):
            # Lies in metadata (claimed 512 bytes) but streams 2048 bytes!
            return httpx.Response(200, content=b"x" * 2048)
        if request.url.path.endswith("/corrupt_md5"):
            return httpx.Response(200, content=b"tampered-video-bytes")
        if request.url.path.endswith("/empty_file"):
            return httpx.Response(200, content=b"")
        return httpx.Response(404)

    client = GoogleDriveFileClient(
        transport=httpx.MockTransport(_lying_stream_handler),
        chunk_size=256,
    )

    declared_oversize = DriveRemoteVideo(
        file_id="declared_oversize",
        name="big.mp4",
        mime_type="video/mp4",
        size_bytes=4096,
        md5_checksum=None,
        modified_time="2026-11-11T10:00:00Z",
        version="1",
    )
    dest_declared = tmp_path / "declared.mp4"
    with pytest.raises(DriveQuotaExceededError) as exc_meta:
        client.download_video_to_path(
            access_token="ya29.tok",
            file_meta=declared_oversize,
            dest_path=dest_declared,
            plan_name="tiny_test_plan",
        )
    assert exc_meta.value.status_code == 413
    assert not network_hit
    assert not dest_declared.exists()

    # 2) Lying metadata (claims 512 bytes, streams 2048 bytes) -> aborted mid-stream with 413 & temp unlinked.
    lying_meta = DriveRemoteVideo(
        file_id="oversize_stream",
        name="lying.mp4",
        mime_type="video/mp4",
        size_bytes=512,
        md5_checksum=None,
        modified_time="2026-11-11T10:00:00Z",
        version="1",
    )
    dest_lying = tmp_path / "lying.mp4"
    with pytest.raises(DriveQuotaExceededError) as exc_stream:
        client.download_video_to_path(
            access_token="ya29.tok",
            file_meta=lying_meta,
            dest_path=dest_lying,
            plan_name="tiny_test_plan",
        )
    assert exc_stream.value.status_code == 413
    assert not dest_lying.exists()
    assert list(tmp_path.glob("*.part")) == []

    # 3) Corrupt MD5 checksum -> rejected with 422 & temp unlinked.
    corrupt_meta = DriveRemoteVideo(
        file_id="corrupt_md5",
        name="corrupt.mp4",
        mime_type="video/mp4",
        size_bytes=20,
        md5_checksum="0" * 32,
        modified_time="2026-11-11T10:00:00Z",
        version="1",
    )
    dest_corrupt = tmp_path / "corrupt.mp4"
    with pytest.raises(DriveAutomationError) as exc_md5:
        client.download_video_to_path(
            access_token="ya29.tok",
            file_meta=corrupt_meta,
            dest_path=dest_corrupt,
            plan_name="tiny_test_plan",
        )
    assert exc_md5.value.status_code == 422
    assert not dest_corrupt.exists()
    assert list(tmp_path.glob("*.part")) == []

    # 4) Empty 0-byte body -> rejected with 422.
    empty_meta = DriveRemoteVideo(
        file_id="empty_file",
        name="empty.mp4",
        mime_type="video/mp4",
        size_bytes=None,
        md5_checksum=None,
        modified_time="2026-11-11T10:00:00Z",
        version="1",
    )
    with pytest.raises(DriveAutomationError) as exc_empty:
        client.download_video_to_path(
            access_token="ya29.tok",
            file_meta=empty_meta,
            dest_path=tmp_path / "empty.mp4",
            plan_name="tiny_test_plan",
        )
    assert exc_empty.value.status_code == 422


def test_end_to_end_watch_cycle_idempotency_revision_reingest_and_writeback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(netguard, "_resolve", _fake_public_dns)

    v1_bytes = b"fake-mp4-binary-payload-revision-1"
    v1_md5 = hashlib.md5(v1_bytes, usedforsecurity=False).hexdigest()
    v2_bytes = b"fake-mp4-binary-payload-revision-2-updated"
    v2_md5 = hashlib.md5(v2_bytes, usedforsecurity=False).hexdigest()

    current_payload = {"bytes": v1_bytes, "md5": v1_md5, "version": "1"}
    uploaded_parts: list[dict[str, object]] = []

    def _drive_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        assert auth == "Bearer ya29.live_drive_file_token"

        if request.method == "GET" and request.url.path == "/drive/v3/files":
            q = request.url.params.get("q", "")
            assert "'folder_raw_in_01' in parents" in q
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "drv_video_001",
                            "name": "founder_interview.mp4",
                            "mimeType": "video/mp4",
                            "size": str(len(current_payload["bytes"])),
                            "md5Checksum": current_payload["md5"],
                            "modifiedTime": "2026-11-11T10:15:00Z",
                            "version": current_payload["version"],
                        },
                        {
                            # Output file tagged with studio_generated="true" is skipped even if listed.
                            "id": "drv_already_generated",
                            "name": "rendered_clip.mp4",
                            "mimeType": "video/mp4",
                            "size": "128",
                            "md5Checksum": "a" * 32,
                            "appProperties": {"studio_generated": "true"},
                        },
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/drive/v3/files/drv_video_001":
            assert request.url.params.get("alt") == "media"
            return httpx.Response(200, content=current_payload["bytes"])
        if request.method == "POST" and request.url.path == "/upload/drive/v3/files":
            assert request.url.params.get("uploadType") == "multipart"
            raw_body = request.content
            content_type = request.headers["Content-Type"]
            assert content_type.startswith("multipart/related; boundary=")
            boundary = content_type.split("boundary=", 1)[1].strip()
            segments = raw_body.split(f"--{boundary}".encode("ascii"))
            meta_segment = segments[1]
            media_segment = segments[2]
            meta_json_bytes = meta_segment.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
            meta = json.loads(meta_json_bytes.decode("utf-8"))
            media_bytes = media_segment.split(b"\r\n\r\n", 1)[1]
            if media_bytes.endswith(b"\r\n"):
                media_bytes = media_bytes[:-2]
            upload_idx = len(uploaded_parts) + 1
            drive_out_id = f"drv_out_{upload_idx:03d}"
            uploaded_parts.append({"id": drive_out_id, "meta": meta, "size": len(media_bytes)})
            return httpx.Response(
                200,
                json={
                    "id": drive_out_id,
                    "name": meta["name"],
                    "mimeType": meta["mimeType"],
                    "size": str(len(media_bytes)),
                    "md5Checksum": hashlib.md5(media_bytes, usedforsecurity=False).hexdigest(),
                    "webViewLink": f"https://drive.google.com/file/d/{drive_out_id}/view",
                    "appProperties": meta["appProperties"],
                },
            )
        return httpx.Response(404, json={"error": {"message": "not found"}})

    client = GoogleDriveFileClient(transport=httpx.MockTransport(_drive_handler))
    store = DriveFolderAutomationStore(
        tmp_path / "automation.sqlite3",
        staging_root=tmp_path / "staging",
    )

    conn = store.save_connection(
        tenant_id="tenant_a",
        access_token="ya29.live_drive_file_token",
        refresh_token="1//refresh_secret_token",
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
        account_email="creator@example.com",
    )
    assert "ya29.live_drive_file_token" not in json.dumps(conn.to_public_dict())
    assert "1//refresh_secret_token" not in json.dumps(conn.to_public_dict())

    watch = store.create_watch(
        tenant_id="tenant_a",
        connection_id=conn.connection_id,
        input_folder_id="folder_raw_in_01",
        output_folder_id="folder_renders_out_01",
        template="cinematic",
        voice="am_michael",
        clips_count=3,
        plan_name="pro",
        name="Podcast Raw Uploads",
    )

    created_jobs: list[DriveJobCreationRequest] = []

    def _job_creator(req: DriveJobCreationRequest) -> str:
        created_jobs.append(req)
        return f"job_{len(created_jobs):03d}"

    # Cycle 1: discovers drv_video_001, downloads, creates job_001.
    summary1 = run_folder_watch_cycle(
        store,
        tenant_id="tenant_a",
        watch_id=watch.watch_id,
        client=client,
        job_creator=_job_creator,
    )
    assert summary1.discovered_count == 1
    assert summary1.jobs_created_count == 1
    assert summary1.duplicates_skipped == 0
    assert len(created_jobs) == 1
    assert created_jobs[0].template == "cinematic"
    assert created_jobs[0].voice == "am_michael"
    assert created_jobs[0].staged_path.read_bytes() == v1_bytes

    # Cycle 2: identical md5Checksum -> 0 duplicate jobs created!
    summary2 = run_folder_watch_cycle(
        store,
        tenant_id="tenant_a",
        watch_id=watch.watch_id,
        client=client,
        job_creator=_job_creator,
    )
    assert summary2.jobs_created_count == 0
    assert summary2.duplicates_skipped == 1
    assert len(created_jobs) == 1

    # Pause watch -> skips polling cleanly.
    store.set_watch_paused("tenant_a", watch.watch_id, paused=True)
    summary_paused = run_folder_watch_cycle(
        store,
        tenant_id="tenant_a",
        watch_id=watch.watch_id,
        client=client,
        job_creator=_job_creator,
    )
    assert summary_paused.skipped_paused is True
    assert summary_paused.jobs_created_count == 0
    store.set_watch_paused("tenant_a", watch.watch_id, paused=False)

    # Cycle 3: remote file replaced with new revision (v2_md5) -> triggers job_002!
    current_payload["bytes"] = v2_bytes
    current_payload["md5"] = v2_md5
    current_payload["version"] = "2"

    summary3 = run_folder_watch_cycle(
        store,
        tenant_id="tenant_a",
        watch_id=watch.watch_id,
        client=client,
        job_creator=_job_creator,
    )
    assert summary3.jobs_created_count == 1
    assert len(created_jobs) == 2

    # Writeback completed render (.mp4 + .srt + manifest .json) into output_folder_id.
    items = store.list_sync_items("tenant_a", watch_id=watch.watch_id)
    assert len(items) == 2
    first_item = items[0]
    assert first_item.state == "job_created"

    renders_root = tmp_path / "renders"
    renders_root.mkdir()
    rendered_mp4 = renders_root / "job_001_final.mp4"
    rendered_srt = renders_root / "job_001_final.srt"
    rendered_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42rendered-video-stream")
    rendered_srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello world\n", encoding="utf-8")

    wb = write_completed_job_to_drive(
        store,
        tenant_id="tenant_a",
        item_id=first_item.item_id,
        client=client,
        output_mp4_path=rendered_mp4,
        allowed_output_root=renders_root,
        captions_srt_path=rendered_srt,
        include_manifest_json=True,
    )
    assert wb.output_drive_file_id == "drv_out_001"
    assert wb.caption_drive_file_id == "drv_out_002"
    assert wb.manifest_drive_file_id == "drv_out_003"
    assert wb.output_sha256 == hashlib.sha256(rendered_mp4.read_bytes()).hexdigest()

    mp4_meta = uploaded_parts[0]["meta"]
    assert isinstance(mp4_meta, dict)
    assert mp4_meta["parents"] == ["folder_renders_out_01"]
    assert mp4_meta["appProperties"] == {
        "job_id": "job_001",
        "watch_id": watch.watch_id,
        "source_drive_file_id": "drv_video_001",
        "studio_generated": "true",
    }

    updated_item = store.get_sync_item("tenant_a", first_item.item_id)
    assert updated_item.state == "completed"
    assert updated_item.output_drive_file_id == "drv_out_001"
    assert updated_item.caption_drive_file_id == "drv_out_002"


def test_writeback_rejects_path_traversal_and_symlinks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(netguard, "_resolve", _fake_public_dns)

    def _mock_drive(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/drive/v3/files":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "drv_vid_99",
                            "name": "clip.mp4",
                            "mimeType": "video/mp4",
                            "size": "12",
                            "md5Checksum": hashlib.md5(
                                b"123456789012",
                                usedforsecurity=False,
                            ).hexdigest(),
                        }
                    ]
                },
            )
        return httpx.Response(200, content=b"123456789012")

    client = GoogleDriveFileClient(transport=httpx.MockTransport(_mock_drive))
    store = DriveFolderAutomationStore(tmp_path / "db.sqlite3")
    conn = store.save_connection(
        tenant_id="tenant_a",
        access_token="ya29.tok",
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
    )
    watch = store.create_watch(
        tenant_id="tenant_a",
        connection_id=conn.connection_id,
        input_folder_id="in_folder_99",
        output_folder_id="out_folder_99",
    )
    run_folder_watch_cycle(
        store,
        tenant_id="tenant_a",
        watch_id=watch.watch_id,
        client=client,
        job_creator=lambda _: "job_99",
    )
    item = store.list_sync_items("tenant_a", watch_id=watch.watch_id)[0]

    allowed_root = tmp_path / "allowed_out"
    allowed_root.mkdir()
    outside_mp4 = tmp_path / "secret_outside.mp4"
    outside_mp4.write_bytes(b"secret-mp4")

    # 1) '..' traversal path rejected with 422
    with pytest.raises(DriveAutomationError) as exc_trav:
        write_completed_job_to_drive(
            store,
            tenant_id="tenant_a",
            item_id=item.item_id,
            client=client,
            output_mp4_path=allowed_root / ".." / "secret_outside.mp4",
            allowed_output_root=allowed_root,
        )
    assert exc_trav.value.status_code == 422

    # 2) Symlink inside allowed_root pointing outside rejected with 422
    symlink_mp4 = allowed_root / "escape.mp4"
    symlink_mp4.symlink_to(outside_mp4)
    with pytest.raises(DriveAutomationError) as exc_sym:
        write_completed_job_to_drive(
            store,
            tenant_id="tenant_a",
            item_id=item.item_id,
            client=client,
            output_mp4_path=symlink_mp4,
            allowed_output_root=allowed_root,
        )
    assert exc_sym.value.status_code == 422


def test_cross_tenant_404_isolation_template_voice_validation_and_secret_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(netguard, "_resolve", _fake_public_dns)
    store = DriveFolderAutomationStore(tmp_path / "isolation.sqlite3")
    conn_a = store.save_connection(
        tenant_id="tenant_a",
        access_token="ya29.alpha_secret_token",
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
    )
    watch_a = store.create_watch(
        tenant_id="tenant_a",
        connection_id=conn_a.connection_id,
        input_folder_id="alpha_in_001",
        output_folder_id="alpha_out_001",
        template="bold",
        voice="af_bella",
        clips_count=4,
        plan_name="free",
    )

    # Invalid template / voice / clips_count / plan_name / folder pair -> 422
    for bad_kwargs in [
        {"template": "nonexistent-template"},
        {"voice": "invalid_voice_id"},
        {"clips_count": 0},
        {"clips_count": 11},
        {"plan_name": "enterprise_nonexistent"},
        {"input_folder_id": "same_folder_1", "output_folder_id": "same_folder_1"},
    ]:
        kwargs = {
            "tenant_id": "tenant_a",
            "connection_id": conn_a.connection_id,
            "input_folder_id": "alpha_in_002",
            "output_folder_id": "alpha_out_002",
            **bad_kwargs,
        }
        with pytest.raises(DriveAutomationError) as exc_bad:
            store.create_watch(**kwargs)
        assert exc_bad.value.status_code == 422

    # Strict 404 (never 403) across every cross-tenant operation
    with pytest.raises(DriveAutomationNotFoundError) as exc_conn:
        store.get_connection("tenant_b", conn_a.connection_id)
    assert exc_conn.value.status_code == 404

    with pytest.raises(DriveAutomationNotFoundError):
        store.create_watch(
            tenant_id="tenant_b",
            connection_id=conn_a.connection_id,
            input_folder_id="beta_in_001",
            output_folder_id="beta_out_001",
        )

    with pytest.raises(DriveAutomationNotFoundError) as exc_watch:
        store.get_watch("tenant_b", watch_a.watch_id)
    assert exc_watch.value.status_code == 404

    with pytest.raises(DriveAutomationNotFoundError):
        store.update_watch("tenant_b", watch_a.watch_id, name="Hijack")

    with pytest.raises(DriveAutomationNotFoundError):
        store.set_watch_paused("tenant_b", watch_a.watch_id, paused=True)

    with pytest.raises(DriveAutomationNotFoundError):
        store.delete_watch("tenant_b", watch_a.watch_id)

    with pytest.raises(DriveAutomationNotFoundError):
        store.list_sync_items("tenant_b", watch_id=watch_a.watch_id)

    # Pre-sync token scope tamper check: if DB row scopes were widened to drive.readonly, sync refuses with 422!
    with store._connect() as db:
        db.execute(
            "UPDATE drive_connections SET granted_scopes_json = ? WHERE connection_id = ?",
            (json.dumps(["https://www.googleapis.com/auth/drive.readonly"]), conn_a.connection_id),
        )
    client_noop = GoogleDriveFileClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"files": []}))
    )
    with pytest.raises(DriveScopeError) as exc_tampered:
        run_folder_watch_cycle(
            store,
            tenant_id="tenant_a",
            watch_id=watch_a.watch_id,
            client=client_noop,
            job_creator=lambda _: "job_never",
        )
    assert exc_tampered.value.status_code == 422

    # Restore valid scope & verify 401/500 error responses scrub leaked tokens/secrets.
    store.update_connection_tokens(
        "tenant_a",
        conn_a.connection_id,
        access_token="ya29.super_secret_live_tok",
        refresh_token="1//super_secret_refresh_tok",
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
    )

    fake_csec = "GOC" + "SPX-aaaa1111"
    fake_code = "authcode" + "9999"

    def _leaky_500_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            text=(
                '{"error":"invalid Credentials Authorization: Bearer ya29.super_secret_live_tok '
                "access_token=ya29.super_secret_live_tok refresh_token=1//super_secret_refresh_tok "
                f'client_secret={fake_csec}"}}'
            ),
        )

    leaky_client = GoogleDriveFileClient(transport=httpx.MockTransport(_leaky_500_handler))
    with pytest.raises(DriveApiError) as exc_api:
        run_folder_watch_cycle(
            store,
            tenant_id="tenant_a",
            watch_id=watch_a.watch_id,
            client=leaky_client,
            job_creator=lambda _: "job_never",
        )
    msg = str(exc_api.value)
    assert exc_api.value.status_code == 502
    assert "ya29.super_secret_live_tok" not in msg
    assert "1//super_secret_refresh_tok" not in msg
    assert fake_csec not in msg

    scrubbed = scrub_drive_secrets(f"Authorization: Bearer abc.def.ghi code={fake_code} client_secret={fake_csec}")
    assert "abc.def.ghi" not in scrubbed
    assert fake_code not in scrubbed
    assert fake_csec not in scrubbed


def test_pagination_tokeninfo_failed_item_scrubbing_and_item_cross_tenant_404(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(netguard, "_resolve", _fake_public_dns)

    def _paged_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com" and req.url.path == "/tokeninfo":
            if req.headers.get("Authorization") == "Bearer ya29.over_scoped":
                return httpx.Response(
                    200,
                    json={"scope": "https://www.googleapis.com/auth/drive"},
                )
            return httpx.Response(
                200,
                json={"scope": f"{ALLOWED_DRIVE_SCOPE} openid"},
            )
        if req.url.path == "/drive/v3/files":
            if req.url.params.get("pageToken") == "page_2_tok":
                return httpx.Response(
                    200,
                    json={
                        "files": [
                            {
                                "id": "vid_bad_dl",
                                "name": "broken.webm",
                                "mimeType": "video/webm",
                                "size": "16",
                                "md5Checksum": "f" * 32,
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "vid_ok_p1",
                            "name": "good.mov",
                            "mimeType": "video/quicktime",
                            "size": "9",
                            "md5Checksum": hashlib.md5(
                                b"mov-bytes",
                                usedforsecurity=False,
                            ).hexdigest(),
                        }
                    ],
                    "nextPageToken": "page_2_tok",
                },
            )
        if req.url.path == "/drive/v3/files/vid_ok_p1":
            return httpx.Response(200, content=b"mov-bytes")
        if req.url.path == "/drive/v3/files/vid_bad_dl":
            return httpx.Response(
                500,
                text="upstream crash Bearer ya29.secret_page_tok refresh_token=1//secret_ref",
            )
        return httpx.Response(404)

    client = GoogleDriveFileClient(transport=httpx.MockTransport(_paged_handler))
    assert client.verify_remote_token_scopes("ya29.least_priv") == (
        ALLOWED_DRIVE_SCOPE,
        "openid",
    )
    with pytest.raises(DriveScopeError):
        client.verify_remote_token_scopes("ya29.over_scoped")

    store = DriveFolderAutomationStore(tmp_path / "paged.sqlite3")
    conn = store.save_connection(
        tenant_id="tenant_one",
        access_token="ya29.secret_page_tok",
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
    )
    watch = store.create_watch(
        tenant_id="tenant_one",
        connection_id=conn.connection_id,
        input_folder_id="paged_in_001",
        output_folder_id="paged_out_001",
    )

    summary = run_folder_watch_cycle(
        store,
        tenant_id="tenant_one",
        watch_id=watch.watch_id,
        client=client,
        job_creator=lambda req: f"job_for_{req.drive_file_id}",
    )
    assert summary.discovered_count == 2
    assert summary.jobs_created_count == 1
    assert summary.failed_count == 1

    items = {it.drive_file_id: it for it in store.list_sync_items("tenant_one")}
    assert items["vid_ok_p1"].state == "job_created"
    assert items["vid_bad_dl"].state == "failed"
    assert items["vid_bad_dl"].error_message is not None
    assert "ya29.secret_page_tok" not in items["vid_bad_dl"].error_message
    assert "1//secret_ref" not in items["vid_bad_dl"].error_message

    ok_item = items["vid_ok_p1"]
    with pytest.raises(DriveAutomationNotFoundError) as exc_item:
        store.get_sync_item("tenant_two", ok_item.item_id)
    assert exc_item.value.status_code == 404

    with pytest.raises(DriveAutomationNotFoundError):
        run_folder_watch_cycle(
            store,
            tenant_id="tenant_two",
            watch_id=watch.watch_id,
            client=client,
            job_creator=lambda _: "never",
        )

    out_dir = tmp_path / "out_renders"
    out_dir.mkdir()
    sample_mp4 = out_dir / "out.mp4"
    sample_mp4.write_bytes(b"mp4-bytes")
    with pytest.raises(DriveAutomationNotFoundError) as exc_wb:
        write_completed_job_to_drive(
            store,
            tenant_id="tenant_two",
            item_id=ok_item.item_id,
            client=client,
            output_mp4_path=sample_mp4,
            allowed_output_root=out_dir,
        )
    assert exc_wb.value.status_code == 404

    with pytest.raises(DriveAutomationNotFoundError):
        store.delete_connection("tenant_two", conn.connection_id)


def test_store_encrypts_oauth_tokens_at_rest_and_lists_connections_per_tenant(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "encrypted.sqlite3"
    store = DriveFolderAutomationStore(db_path, signing_secret="super-secret-signing-key-for-tests")
    access_plain = "ya29.encrypted_access_token_xyz"
    refresh_plain = "1//encrypted_refresh_token_xyz"

    conn_a = store.save_connection(
        tenant_id="11111111-1111-4111-8111-111111111111",
        access_token=access_plain,
        refresh_token=refresh_plain,
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
        account_email="ops-a@example.com",
    )
    conn_b = store.save_connection(
        tenant_id="22222222-2222-4222-8222-222222222222",
        access_token="ya29.other_tenant_token",
        granted_scopes=[ALLOWED_DRIVE_SCOPE],
        account_email="ops-b@example.com",
    )

    # Raw SQLite columns must store ciphertext (v1:...) and never plaintext tokens.
    with sqlite3.connect(str(db_path)) as raw:
        row = raw.execute(
            "SELECT access_token, refresh_token FROM drive_connections WHERE connection_id = ?",
            (conn_a.connection_id,),
        ).fetchone()
        assert row is not None
        assert row[0].startswith("v1:") and access_plain not in row[0]
        assert row[1].startswith("v1:") and refresh_plain not in row[1]

    # Decryption succeeds for the owning tenant and fails with a rotated secret.
    opened = store._get_connection_with_tokens("11111111-1111-4111-8111-111111111111", conn_a.connection_id)
    assert opened.access_token == access_plain
    assert opened.refresh_token == refresh_plain

    wrong_key_store = DriveFolderAutomationStore(db_path, signing_secret="different-signing-secret")
    with pytest.raises(DriveAutomationError, match="could not be decrypted"):
        wrong_key_store._get_connection_with_tokens("11111111-1111-4111-8111-111111111111", conn_a.connection_id)

    # list_connections is strictly tenant-scoped and never exposes tokens.
    list_a = store.list_connections("11111111-1111-4111-8111-111111111111")
    list_b = store.list_connections("22222222-2222-4222-8222-222222222222")
    assert [c.connection_id for c in list_a] == [conn_a.connection_id]
    assert [c.connection_id for c in list_b] == [conn_b.connection_id]
    assert access_plain not in json.dumps(list_a[0].to_public_dict())
    assert refresh_plain not in json.dumps(list_a[0].to_public_dict())
