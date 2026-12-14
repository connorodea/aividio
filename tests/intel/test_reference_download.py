"""Tests for opt-in, analysis-only reference downloads (VS-15-001, ported from PR #335)."""

from __future__ import annotations

import json
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from video_studio.config import Settings
from video_studio.intel import reference_download as download
from video_studio.intel.reference_download import (
    ReferenceDownloadError,
    YtDlpReferenceMediaProvider,
    blocklist,
    blocklist_entry,
    cleanup_work,
    is_platform_url,
    page_url,
)
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

VIDEO_URL = "https://www.youtube.com/watch?v=1ps0SOVIX5M"
METADATA = {
    "_type": "video",
    "id": "1ps0SOVIX5M",
    "webpage_url": VIDEO_URL,
    "title": "Sample Reference",
    "channel": "Ref Channel",
    "channel_id": "UC1234567890",
    "duration": 120.0,
    "chapters": [{"start_time": 0.0, "end_time": 60.0}, {"start_time": 60.0, "end_time": 120.0}],
    "formats": [
        {"format_id": "137", "vcodec": "avc1", "height": 1080},
        {"format_id": "135", "vcodec": "avc1", "height": 480},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a"},
    ],
}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        signing_secret="s" * 40,
        reference_downloads=True,
        reference_daily_downloads=2,
        reference_max_seconds=300,
        reference_max_bytes=1024 * 1024,
    )


def _install_fake_yt_dlp(monkeypatch, *, media: bytes = b"mp4-bytes", metadata: dict | None = None, stderr: str = ""):
    calls: list[list[str]] = []

    def fake_run_bounded(cmd, *, timeout, env=None, cwd=None, text=False, on_tick=None, tick_interval_s=0.25, **kw):
        assert isinstance(cmd, list)
        assert "--no-playlist" in cmd and "--ignore-config" in cmd
        assert "VS_SIGNING_SECRET" not in (env or {})
        calls.append(cmd)
        if on_tick is not None:
            on_tick()
        if "--dump-single-json" in cmd:
            if stderr and not media:
                return subprocess.CompletedProcess(cmd, 1, "", stderr)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(METADATA if metadata is None else metadata), "")
        info_path = Path(cmd[cmd.index("--load-info-json") + 1])
        stored = json.loads(info_path.read_bytes())
        assert "webpage_url" not in stored
        assert [fmt.get("height") for fmt in stored["formats"]] == [480, None]
        output = Path(cmd[cmd.index("--output") + 1].replace("%(ext)s", "mp4"))
        if stderr:
            output.with_suffix(".mp4.part").write_bytes(media)
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        output.write_bytes(media)
        if on_tick is not None:
            on_tick()
        return subprocess.CompletedProcess(cmd, 0, f"{output}\n", "")

    monkeypatch.setattr(download, "run_bounded", fake_run_bounded)
    return calls


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://youtu.be/1ps0SOVIX5M?t=12", "https://www.youtube.com/watch?v=1ps0SOVIX5M"),
        ("https://www.youtube.com/shorts/Y9DYzx8fCwU", "https://www.youtube.com/watch?v=Y9DYzx8fCwU"),
        ("https://www.tiktok.com/@creator/video/123456789", "https://www.tiktok.com/@creator/video/123456789"),
        ("https://www.instagram.com/reel/AbCdEf123/", "https://www.instagram.com/reel/AbCdEf123/"),
    ],
)
def test_page_url_canonicalizes_allowed_platforms(raw: str, expected: str) -> None:
    assert is_platform_url(raw) is True
    assert page_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil-youtube.com/watch?v=1ps0SOVIX5M",
        "https://user:pass@www.youtube.com/watch?v=1ps0SOVIX5M",
        "https://www.youtube.com:8443/watch?v=1ps0SOVIX5M",
        "https://www.youtube.com/playlist?list=PL123",
        "http://127.0.0.1/watch?v=1ps0SOVIX5M",
    ],
)
def test_page_url_rejects_disallowed_hosts_ports_creds_and_playlists(bad_url: str) -> None:
    with pytest.raises(ReferenceDownloadError) as exc:
        page_url(bad_url)
    assert exc.value.retryable is False


def test_disabled_by_default_refuses_before_running(tmp_path: Path, monkeypatch) -> None:
    calls = _install_fake_yt_dlp(monkeypatch)
    cfg = Settings(data_dir=tmp_path / "data", signing_secret="s" * 40, reference_downloads=False)
    prov = YtDlpReferenceMediaProvider(tenant_id=uuid.uuid4(), settings=cfg)
    with pytest.raises(ReferenceDownloadError, match="unavailable") as exc:
        prov.fetch_profile_media(VIDEO_URL, tmp_path / "work")
    assert exc.value.retryable is False
    assert calls == []


def test_download_enforces_480p_quota_blocklist_429_retryable_and_audit_cleanup(
    settings: Settings, tmp_path: Path, monkeypatch
) -> None:
    tenant_id = uuid.uuid4()
    audit_events: list[tuple[str, dict]] = []
    monkeypatch.setattr(download, "audit", lambda event, **fields: audit_events.append((event, fields)))

    calls = _install_fake_yt_dlp(monkeypatch, media=b"video-payload")
    work = tmp_path / "work1"
    work.mkdir()
    prov = YtDlpReferenceMediaProvider(tenant_id=tenant_id, settings=settings)
    fetched = prov.fetch_profile_media(VIDEO_URL, work)
    assert len(calls) == 2
    assert fetched.video_path.is_file()
    assert fetched.provenance == REFERENCE_ANALYSIS_ONLY
    assert len(fetched.chapters or ()) == 2
    assert fetched.source is not None and fetched.source["channel_id"] == "UC1234567890"

    cleanup_work(work, analysis_ok=True)
    assert not work.exists()
    assert len(audit_events) == 1
    assert audit_events[0][0] == "reference.download"
    assert audit_events[0][1]["outcome"] == "succeeded"
    assert audit_events[0][1]["deleted_at"] is not None

    # HTTP 429 from yt-dlp maps to retryable ReferenceDownloadError (ProviderError subclass).
    _install_fake_yt_dlp(monkeypatch, media=b"", stderr="ERROR: HTTP Error 429: Too Many Requests")
    work_429 = tmp_path / "work429"
    work_429.mkdir()
    with pytest.raises(ReferenceDownloadError, match="temporarily unavailable") as err_429:
        prov.fetch_profile_media(VIDEO_URL, work_429)
    assert err_429.value.retryable is True

    # Quota cap reached (limit=2; the 429 above failed during metadata before reserving).
    _install_fake_yt_dlp(monkeypatch, media=b"second")
    work2 = tmp_path / "work2"
    work2.mkdir()
    prov.fetch_profile_media(VIDEO_URL, work2)
    work3 = tmp_path / "work3"
    work3.mkdir()
    with pytest.raises(ReferenceDownloadError, match="Daily reference download limit"):
        prov.fetch_profile_media(VIDEO_URL, work3)

    # Midnight UTC resets daily quota.
    monkeypatch.setattr(download, "utcnow", lambda: datetime.fromisoformat("2040-01-02T00:00:00+00:00"))
    # Blocklist by channel ID blocks download immediately after metadata check.
    entry = blocklist_entry("UC1234567890")
    with blocklist(settings, shared=False) as entries:
        entries.add(entry)
    work4 = tmp_path / "work4"
    work4.mkdir()
    with pytest.raises(ReferenceDownloadError, match="blocked by a rights-holder"):
        prov.fetch_profile_media(VIDEO_URL, work4)
