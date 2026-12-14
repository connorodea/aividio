"""Unit tests for owner-attested YouTube & social video link imports (VS-09-007)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from video_studio import link_import as li
from video_studio.providers import netguard


def _public_dns(_host: str, port: int, proto: int = 0):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


# ---------- rights attestation validation ----------


def test_validate_link_rights_accepts_valid_owner_statement():
    now = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
    att = li.validate_link_rights(
        rights_attested=True,
        rights_statement="  I own the copyright   to this video and authorize import.  ",
        attested_by="creator@example.com",
        license_basis="owner",
        attested_at=now,
        attribution="Creator Studio",
    )
    assert att.rights_attested is True
    assert att.rights_statement == "I own the copyright to this video and authorize import."
    assert att.attested_by == "creator@example.com"
    assert att.license_basis == "owner"
    assert att.attested_at == now
    assert att.attribution == "Creator Studio"


@pytest.mark.parametrize("bad_flag", [False, None, "true", 1, 0])
def test_validate_link_rights_rejects_non_true_boolean(bad_flag):
    with pytest.raises(li.LinkRightsAttestationError, match="rights_attested"):
        li.validate_link_rights(
            rights_attested=bad_flag,
            rights_statement="I own the copyright to this video and authorize import.",
            attested_by="creator@example.com",
        )


@pytest.mark.parametrize("bad_stmt", ["", "   ", "owned", "too short", "x" * 1001, None])
def test_validate_link_rights_rejects_missing_or_invalid_statement(bad_stmt):
    with pytest.raises(li.LinkRightsAttestationError, match="rights_statement"):
        li.validate_link_rights(
            rights_attested=True,
            rights_statement=bad_stmt,
            attested_by="creator@example.com",
        )


def test_validate_link_rights_rejects_bad_attested_by_license_and_naive_timestamp():
    with pytest.raises(li.LinkRightsAttestationError, match="attested_by"):
        li.validate_link_rights(
            rights_attested=True,
            rights_statement="I own the copyright to this video and authorize import.",
            attested_by="   ",
        )
    with pytest.raises(li.LinkRightsAttestationError, match="license_basis"):
        li.validate_link_rights(
            rights_attested=True,
            rights_statement="I own the copyright to this video and authorize import.",
            attested_by="creator@example.com",
            license_basis="stolen",
        )
    with pytest.raises(li.LinkRightsAttestationError, match="timezone-aware"):
        li.validate_link_rights(
            rights_attested=True,
            rights_statement="I own the copyright to this video and authorize import.",
            attested_by="creator@example.com",
            attested_at=datetime(2026, 12, 13, 18, 0),  # naive
        )


# ---------- URL validation, platform classification, and SSRF guard ----------


@pytest.mark.parametrize(
    ("raw_url", "expected_platform", "expected_id", "expected_downloader"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12", "youtube", "dQw4w9WgXcQ", "yt-dlp"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube", "dQw4w9WgXcQ", "yt-dlp"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube", "dQw4w9WgXcQ", "yt-dlp"),
        ("https://www.tiktok.com/@creator/video/7123456789012345678", "tiktok", "7123456789012345678", "yt-dlp"),
        ("https://www.instagram.com/reel/CxYz12345Ab/", "instagram", "CxYz12345Ab", "yt-dlp"),
        ("https://x.com/creator/status/1823456789012345678", "x", "1823456789012345678", "yt-dlp"),
        ("https://vimeo.com/123456789", "vimeo", "123456789", "yt-dlp"),
        ("https://www.linkedin.com/posts/creator_video-12345", "linkedin", None, "yt-dlp"),
        ("https://www.reddit.com/r/videos/comments/abc123/my_video/", "reddit", None, "yt-dlp"),
        ("https://media.example.com/owner/clip.mp4?token=secret", "direct", None, "http"),
    ],
)
def test_validate_import_url_classifies_and_canonicalizes(
    monkeypatch, raw_url, expected_platform, expected_id, expected_downloader
):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    parsed = li.validate_import_url(raw_url)
    assert parsed.platform == expected_platform
    assert parsed.external_video_id == expected_id
    assert parsed.downloader == expected_downloader
    # Direct links strip signed query strings from canonical provenance URL
    if expected_platform == "direct":
        assert "token=secret" not in parsed.canonical_url
        assert parsed.canonical_url == "https://media.example.com/owner/clip.mp4"
    if expected_platform == "youtube":
        assert parsed.canonical_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "file:///etc/passwd",
        "ftp://media.example.com/video.mp4",
        "https://user:pass@media.example.com/video.mp4",
        "https://www.youtube.com/playlist?list=PL123456",
        "https://www.youtube.com/@channel",
        "https://example.com/bad url.mp4",
        "",
    ],
)
def test_validate_import_url_rejects_bad_schemes_credentials_and_playlists(monkeypatch, bad_url):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    with pytest.raises(li.LinkImportValidationError):
        li.validate_import_url(bad_url)


@pytest.mark.parametrize(
    "private_ip",
    ["127.0.0.1", "::1", "10.0.0.5", "172.16.0.1", "192.168.1.10", "169.254.169.254", "64:ff9b::7f00:1"],
)
def test_validate_import_url_ssrf_blocks_private_and_imds_addresses(monkeypatch, private_ip):
    monkeypatch.setattr(netguard, "_resolve", lambda host, port, proto=0: [(2, 1, 6, "", (private_ip, port))])
    with pytest.raises(li.LinkSsrfError):
        li.validate_import_url("https://internal.example.com/clip.mp4")


# ---------- no-DRM circumvention guard ----------


@pytest.mark.parametrize(
    "metadata",
    [
        {"id": "abc", "_has_drm": True},
        {"id": "abc", "has_drm": True},
        {"id": "abc", "is_drm": True},
        {"id": "abc", "drm": "widevine"},
        {
            "id": "abc",
            "formats": [{"format_id": "1", "has_drm": True}, {"format_id": "2", "protocol": "widevine_dash"}],
        },
    ],
)
def test_check_no_drm_refuses_drm_protected_media(metadata):
    with pytest.raises(li.DrmProtectedError, match="DRM"):
        li.check_no_drm(metadata)


def test_check_no_drm_allows_non_drm_media():
    li.check_no_drm(
        {
            "id": "dQw4w9WgXcQ",
            "_has_drm": False,
            "formats": [{"format_id": "18", "ext": "mp4", "has_drm": False}],
        }
    )


# ---------- DirectHttpAdapter & YtDlpAdapter unit tests ----------


def test_direct_http_adapter_pins_ip_checks_redirects_and_caps_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers["host"]))
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/final.mp4"})
        return httpx.Response(200, content=b"MP4BYTES", headers={"content-length": "8"})

    monkeypatch.setattr(li, "fetch_transport", httpx.MockTransport(handler))
    parsed = li.validate_import_url("https://media.example.com/redirect")
    att = li.validate_link_rights(
        rights_attested=True,
        rights_statement="I own this direct video file and authorize import.",
        attested_by="owner@example.com",
    )
    res = li.DirectHttpAdapter().download(parsed, tmp_path, max_bytes=1024, max_seconds=60, attestation=att)
    assert res.path.read_bytes() == b"MP4BYTES"
    assert res.downloader == "http"
    assert all(url.startswith("https://93.184.216.34") for url, _ in seen)
    assert seen[0][1] == "media.example.com"
    assert seen[1][1] == "cdn.example.com"

    # Rejects redirect pointing to private IP
    def bad_resolve(host: str, port: int, proto: int = 0):
        ip = "127.0.0.1" if host == "cdn.example.com" else "93.184.216.34"
        return [(2, 1, 6, "", (ip, port))]

    monkeypatch.setattr(netguard, "_resolve", bad_resolve)
    with pytest.raises(li.LinkSsrfError):
        li.DirectHttpAdapter().download(parsed, tmp_path, max_bytes=1024, max_seconds=60, attestation=att)


def test_yt_dlp_adapter_uses_run_bounded_scrubbed_env_and_refuses_drm(monkeypatch, tmp_path):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    monkeypatch.setenv("VS_SIGNING_SECRET", "super-secret-must-not-leak")
    parsed = li.validate_import_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    att = li.validate_link_rights(
        rights_attested=True,
        rights_statement="I own the copyright to this YouTube video and authorize import.",
        attested_by="owner@example.com",
    )

    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run_bounded(cmd, *, timeout=None, env=None, **_kwargs):
        calls.append((list(cmd), dict(env or {})))
        if "--dump-single-json" in cmd:
            meta = {
                "id": "dQw4w9WgXcQ",
                "title": "My Original Talk",
                "uploader": "Owner Channel",
                "duration": 15,
                "formats": [{"format_id": "18", "ext": "mp4", "has_drm": False}],
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(meta).encode(), stderr=b"")
        # Download call: write dummy mp4 at the --output template path
        out_idx = cmd.index("--output") + 1
        out_file = Path(cmd[out_idx].replace("%(ext)s", "mp4"))
        out_file.write_bytes(b"fake-mp4-stream")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(li, "run_bounded", fake_run_bounded)
    res = li.YtDlpAdapter(binary="/usr/local/bin/yt-dlp").download(
        parsed, tmp_path, max_bytes=5_000_000, max_seconds=60, attestation=att
    )
    assert res.downloader == "yt-dlp"
    assert res.source_title == "My Original Talk"
    assert res.source_author == "Owner Channel"
    assert res.external_video_id == "dQw4w9WgXcQ"
    assert res.path.read_bytes() == b"fake-mp4-stream"
    assert len(calls) == 2
    for cmd, env in calls:
        assert "VS_SIGNING_SECRET" not in env
        assert "--no-playlist" in cmd
        assert "--no-exec" in cmd
        assert "--allow-unplayable-formats" not in cmd

    # Now simulate DRM-protected metadata -> must refuse before download
    def drm_run_bounded(cmd, **_kwargs):
        meta = {"id": "dQw4w9WgXcQ", "_has_drm": True, "title": "Protected"}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(meta).encode(), stderr=b"")

    monkeypatch.setattr(li, "run_bounded", drm_run_bounded)
    with pytest.raises(li.DrmProtectedError):
        li.YtDlpAdapter(binary="/usr/local/bin/yt-dlp").download(
            parsed, tmp_path, max_bytes=5_000_000, max_seconds=60, attestation=att
        )
