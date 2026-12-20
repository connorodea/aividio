"""Unit and real-media integration tests for internet clip sourcing and fair-use guardrails.

All network calls are mocked (no live downloads). One integration test fetches a bounded segment
from a local ffmpeg-generated fixture via the exact same `fetch_clip_segment` code path, renders
a playable 9:16 (1080x1920) commentary MP4, and verifies duration, audio, resolution, and visible
on-screen attribution overlay pixels with ffprobe + Pillow frame extraction.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import httpx
import pytest
from PIL import Image

from video_studio import clip_sourcing as cs
from video_studio import clip_sourcing_guardrails as csg
from video_studio.config import Settings
from video_studio.providers import netguard


def _make_fixture_mp4(path: Path, *, duration_s: float = 16.0, color: str = "0x102040") -> Path:
    """Create a deterministic H.264 + AAC fixture MP4 using ffmpeg (no network)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=640x360:r=30:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=330:sample_rate=44100:duration={duration_s}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return path


def _make_audio_only_mp4(path: Path, *, duration_s: float = 4.0) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=44100:duration={duration_s}",
        "-c:a",
        "aac",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return path


def _extract_frame(mp4_path: Path, out_png: Path, *, t_seconds: float) -> Image.Image:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-ss",
            f"{t_seconds:.2f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=False,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return Image.open(out_png).convert("RGB")


# ---------- License Normalization & Use-Mode Classification ----------


@pytest.mark.parametrize(
    ("raw", "expected_lic", "expected_mode"),
    [
        ("creativeCommon", "cc-by", "licensed"),
        ("CC-BY-4.0", "cc-by", "licensed"),
        ("CC-BY-SA-3.0", "cc-by-sa", "licensed"),
        ("CC0 1.0", "cc0", "licensed"),
        ("Public domain", "public_domain", "licensed"),
        ("licensed_stock", "licensed_stock", "licensed"),
        ("pexels", "licensed_stock", "licensed"),
        ("youtube", "standard", "fair_use_excerpt"),
        ("standard", "standard", "fair_use_excerpt"),
        ("", "unknown", "fair_use_excerpt"),
        (None, "unknown", "fair_use_excerpt"),
    ],
)
def test_license_normalization_and_use_mode(raw, expected_lic, expected_mode):
    assert csg.normalize_license(raw) == expected_lic
    assert csg.classify_use_mode(raw) == expected_mode


# ---------- Multi-source Search & Ranking (100% Mocked HTTP) ----------


def test_search_official_apis_and_rank_with_mock_transport(monkeypatch):
    monkeypatch.setattr(netguard, "require_public_https", lambda url: None)

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "www.googleapis.com":
            is_cc = request.url.params.get("videoLicense") == "creativeCommon"
            vid = "ccVid001" if is_cc else "newsVid002"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": {"videoId": vid},
                            "snippet": {
                                "title": "Artemis Moon Launch Highlights" if is_cc else "Breaking Artemis Launch Live",
                                "description": "Artemis launch rocket telemetry coverage",
                                "channelTitle": "SpaceCC" if is_cc else "LiveNewsDesk",
                                "publishedAt": "2026-12-12T12:00:00Z",
                                "thumbnails": {"high": {"url": "https://img.example/t.jpg"}},
                            },
                        }
                    ]
                },
            )
        if host == "commons.wikimedia.org":
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "1": {
                                "title": "File:Artemis_Launch_Pad.webm",
                                "imageinfo": [
                                    {
                                        "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Artemis.webm",
                                        "timestamp": "2026-11-01T00:00:00Z",
                                        "width": 1920,
                                        "height": 1080,
                                        "duration": 22.5,
                                        "extmetadata": {
                                            "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                            "Artist": {"value": "<b>Wikimedia User</b>"},
                                            "ImageDescription": {"value": "Artemis rocket launch clip"},
                                        },
                                    }
                                ],
                            }
                        }
                    }
                },
            )
        if host == "images-api.nasa.gov":
            return httpx.Response(
                200,
                json={
                    "collection": {
                        "items": [
                            {
                                "href": "https://images-assets.nasa.gov/video/ART-01/ART-01~orig.mp4",
                                "data": [
                                    {
                                        "nasa_id": "ART-01",
                                        "title": "Artemis Launch Official NASA Footage",
                                        "center": "KSC",
                                        "date_created": "2026-12-10T00:00:00Z",
                                        "description": "Public domain Artemis liftoff footage",
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        if host == "archive.org":
            return httpx.Response(
                200,
                json={
                    "response": {
                        "docs": [
                            {
                                "identifier": "artemis-press-2026",
                                "title": "Artemis Press Briefing Archive",
                                "creator": ["NASA Archive"],
                                "date": "2026-10-05",
                                "licenseurl": "https://creativecommons.org/publicdomain/zero/1.0/",
                                "description": "Press briefing footage",
                            }
                        ]
                    }
                },
            )
        if host == "api.pexels.com":
            return httpx.Response(
                200,
                json={
                    "videos": [
                        {
                            "id": 991,
                            "url": "https://www.pexels.com/video/rocket-launch-991/",
                            "duration": 12,
                            "width": 1080,
                            "height": 1920,
                            "user": {"name": "PexelsShooter"},
                        }
                    ]
                },
            )
        if host == "pixabay.com":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "pageURL": "https://pixabay.com/videos/rocket-launch-77/",
                            "tags": "artemis, rocket, launch",
                            "user": "PixabayPro",
                            "duration": 15,
                            "videos": {"large": {"width": 1920, "height": 1080}},
                        }
                    ]
                },
            )
        if host == "news.example.com":
            html = (
                "<html><head><title>Artemis Launch Eyewitness Clip</title>"
                '<meta name="author" content="FieldReporter">'
                '<meta property="og:video" content="https://cdn.example.com/clip.mp4">'
                "</head><body>Video</body></html>"
            )
            return httpx.Response(200, text=html)
        raise AssertionError(f"Unexpected host {host}")

    cfg = Settings(
        youtube_data_api_key="yt-fake-key",
        pexels_api_key="px-fake-key",
        pixabay_api_key="pb-fake-key",
    )
    result = cs.search_clip_sources(
        "Artemis rocket launch",
        settings=cfg,
        web_urls=["https://news.example.com/artemis-video"],
        limit=20,
        transport=httpx.MockTransport(handler),
        now=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
    )
    assert set(result.sources_queried) == {
        "youtube_cc",
        "wikimedia",
        "public_domain",
        "internet_archive",
        "pexels",
        "pixabay",
        "youtube",
        "web_video",
    }
    assert len(result.candidates) == 8
    adapters = {c.source_adapter for c in result.candidates}
    assert adapters == set(result.sources_queried)

    # Scores are strictly descending
    scores = [c.total_score for c in result.candidates]
    assert scores == sorted(scores, reverse=True)

    by_adapter = {c.source_adapter: c for c in result.candidates}
    assert by_adapter["youtube_cc"].use_mode == "licensed"
    assert by_adapter["youtube"].use_mode == "fair_use_excerpt"
    assert by_adapter["public_domain"].license_detected == "public_domain"
    assert by_adapter["wikimedia"].license_detected == "cc-by-sa"
    assert by_adapter["internet_archive"].license_detected == "cc0"
    assert by_adapter["pexels"].use_mode == "licensed"
    assert by_adapter["web_video"].use_mode == "fair_use_excerpt"

    # cc_only filters out unlicensed youtube/web_video candidates
    cc_res = cs.search_clip_sources(
        "Artemis rocket launch",
        settings=cfg,
        web_urls=["https://news.example.com/artemis-video"],
        cc_only=True,
        limit=20,
        transport=httpx.MockTransport(handler),
    )
    assert all(c.use_mode == "licensed" for c in cc_res.candidates)


def test_rank_candidates_filters_blocked_and_drm():
    cands = [
        cs.ClipCandidate(
            source_url="https://youtube.com/watch?v=blocked1",
            platform="youtube",
            source_adapter="youtube",
            title="Blocked Channel Video",
            channel_owner="BlockedTV",
            license_detected="standard",
        ),
        cs.ClipCandidate(
            source_url="https://drm.example.com/widevine/v1",
            platform="web_video",
            source_adapter="web_video",
            title="DRM Video",
            channel_owner="Studio",
            has_drm=True,
        ),
        cs.ClipCandidate(
            source_url="https://images.nasa.gov/details/ok1",
            platform="nasa_gov",
            source_adapter="public_domain",
            title="Rocket Launch Clip",
            channel_owner="NASA",
            license_detected="public_domain",
        ),
    ]
    blocked = [csg.BlockedSourceRule(block_id="b1", match_kind="channel", value="BlockedTV", reason="DMCA")]
    ranked = cs.rank_candidates(cands, query="rocket launch", blocked_rules=blocked, include_blocked=False)
    assert [c.source_url for c in ranked] == ["https://images.nasa.gov/details/ok1"]

    ranked_with_blocked = cs.rank_candidates(cands, query="rocket launch", blocked_rules=blocked, include_blocked=True)
    assert len(ranked_with_blocked) == 2
    marked = next(c for c in ranked_with_blocked if c.channel_owner == "BlockedTV")
    assert marked.blocked is True and "DMCA" in (marked.blocked_reason or "")


# ---------- Fair-Use Guardrail Validation (Positive & Negative + JSON Pointers) ----------


def _sample_clip(**overrides) -> csg.SourcedClipInfo:
    defaults = {
        "clip_id": "clip-1",
        "source_url": "https://www.youtube.com/watch?v=abc123",
        "domain": "www.youtube.com",
        "platform": "youtube",
        "channel_owner": "BreakingNewsChannel",
        "title": "Press Conference Clip",
        "license_detected": "standard",
        "use_mode": "fair_use_excerpt",
        "attribution_text": "Source: BreakingNewsChannel / Youtube",
        "duration_ms": 6000,
        "source_duration_ms": 120_000,
        "is_music_only": False,
        "has_real_person": True,
        "taken_down": False,
    }
    defaults.update(overrides)
    return csg.SourcedClipInfo(**defaults)


def test_guardrails_accept_compliant_transformative_commentary():
    clip = _sample_clip()
    storyboard = {
        "scenes": [
            {"scene_id": "SC-01", "start_ms": 0, "end_ms": 10000, "duration_ms": 10000, "narration": "Intro analysis"},
            {
                "scene_id": "SC-02",
                "start_ms": 10000,
                "end_ms": 16000,
                "duration_ms": 6000,
                "sourced_clip_id": "clip-1",
                "narration": "Notice how the spokesperson answered the question.",
                "visual": {"kind": "sourced_clip", "sourced_clip_id": "clip-1"},
                "overlays": [{"type": "lower_third", "text": "Source: BreakingNewsChannel / Youtube"}],
            },
            {"scene_id": "SC-03", "start_ms": 16000, "end_ms": 26000, "duration_ms": 10000, "narration": "Outro"},
        ]
    }
    res = csg.validate_storyboard_clip_guardrails(
        storyboard,
        policy=csg.GuardrailPolicy(),
        clips_by_id={"clip-1": clip},
    )
    assert res.valid is True, res.errors
    assert res.summary["unlicensed_ratio"] == pytest.approx(6000 / 26000, rel=1e-3)


def test_guardrails_reject_every_violation_with_json_pointer_rule_and_setting():
    clip = _sample_clip(duration_ms=14_000, source_duration_ms=15_000, is_music_only=True, taken_down=True)
    storyboard = {
        "scenes": [
            {
                "scene_id": "SC-01",
                "start_ms": 0,
                "end_ms": 14_000,
                "duration_ms": 14_000,
                "sourced_clip_id": "clip-1",
                "narration": "",
                "visual": {"kind": "sourced_clip", "sourced_clip_id": "clip-1"},
                "overlays": [],
                "operations": ["deepfake", "voice_clone"],
            }
        ]
    }
    blocked = [csg.BlockedSourceRule(block_id="blk-1", match_kind="domain", value="youtube.com", reason="Policy")]
    res = csg.validate_storyboard_clip_guardrails(
        storyboard,
        policy=csg.GuardrailPolicy(),
        clips_by_id={"clip-1": clip},
        blocked_sources=blocked,
    )
    assert res.valid is False
    by_code = {e.code: e for e in res.errors}
    expected_codes = {
        "source_taken_down",
        "source_blocked",
        "likeness_manipulation_disallowed",
        "fair_use_no_music_only",
        "fair_use_max_excerpt_seconds",
        "fair_use_no_full_repost",
        "fair_use_commentary_required",
        "fair_use_attribution_required",
        "fair_use_max_unlicensed_ratio",
    }
    assert expected_codes <= set(by_code.keys())
    assert by_code["fair_use_max_excerpt_seconds"].pointer == "/scenes/0/duration_ms"
    assert "max_excerpt_seconds" in by_code["fair_use_max_excerpt_seconds"].setting
    assert by_code["fair_use_max_unlicensed_ratio"].pointer == "/scenes"
    assert "max_unlicensed_ratio" in by_code["fair_use_max_unlicensed_ratio"].setting
    assert by_code["fair_use_commentary_required"].pointer == "/scenes/0/narration"
    assert by_code["fair_use_attribution_required"].pointer == "/scenes/0/overlays"
    assert by_code["likeness_manipulation_disallowed"].pointer == "/scenes/0/operations"


def test_real_person_likeness_allowed_for_commentary_but_deepfake_requires_consent():
    # Normal commentary editing ops on a real-person clip are allowed
    assert csg.check_sourced_clip_likeness_safety(["crop", "zoom", "caption"], pointer="/scenes/0/operations") == []

    # Deepfake/face-swap/voice-clone without consent is rejected
    bad = csg.check_sourced_clip_likeness_safety(["face_swap"], pointer="/scenes/0/operations")
    assert len(bad) == 1 and bad[0].code == "likeness_manipulation_disallowed"

    # Invalid consent attestation is rejected
    invalid = csg.check_sourced_clip_likeness_safety(
        ["voice_clone"],
        pointer="/scenes/0/operations",
        consent_attestation={"attested": False, "speaker_name": "Jane"},
    )
    assert len(invalid) == 1 and invalid[0].code == "likeness_consent_invalid"

    # Valid ConsentAttestation satisfies the check
    valid = csg.check_sourced_clip_likeness_safety(
        ["voice_clone"],
        pointer="/scenes/0/operations",
        consent_attestation={
            "attested": True,
            "speaker_name": "Jane Doe",
            "rights_holder": "Jane Doe",
            "statement": "I explicitly authorize voice matching for this commentary project.",
        },
    )
    assert valid == []


# ---------- SSRF Guard & DRM Rejection ----------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com/video.mp4",
        "https://127.0.0.1/internal.mp4",
        "https://169.254.169.254/latest/meta-data/",
        "https://user:pass@example.com/v.mp4",
        "https://10.0.0.5/private.mp4",
    ],
)
def test_fetch_clip_segment_blocks_ssrf_urls(bad_url):
    fake_db = mock.MagicMock()
    with pytest.raises(cs.ClipSourcingValidationError, match="SSRF"):
        cs.fetch_clip_segment(
            fake_db,
            uuid.uuid4(),
            source_url=bad_url,
            segment_in_ms=0,
            segment_out_ms=5000,
        )


def test_fetch_clip_segment_rejects_drm_urls_and_drm_yt_dlp_output(monkeypatch, tmp_path):
    fake_db = mock.MagicMock()
    fake_db.scalars.return_value.all.return_value = []
    fake_db.scalar.return_value = None

    with pytest.raises(cs.ClipSourcingDRMError, match="DRM"):
        cs.fetch_clip_segment(
            fake_db,
            uuid.uuid4(),
            source_url="https://stream.example.com/widevine/manifest.mpd",
            segment_in_ms=0,
            segment_out_ms=5000,
        )

    # Also test DRM stderr detection from yt-dlp runner
    monkeypatch.setattr(netguard, "require_public_https", lambda url: None)
    monkeypatch.setattr(shutil, "which", lambda exe: "/usr/bin/yt-dlp" if exe == "yt-dlp" else shutil.which(exe))

    def fake_run_bounded(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, b"", b"ERROR: This video is DRM protected")

    monkeypatch.setattr(cs, "run_bounded", fake_run_bounded)
    with pytest.raises(cs.ClipSourcingDRMError, match="DRM"):
        cs.fetch_clip_segment(
            fake_db,
            uuid.uuid4(),
            source_url="https://videos.example.com/watch?v=drm123",
            segment_in_ms=0,
            segment_out_ms=5000,
        )


# ---------- Real Media Integration Test: Fetch Local Fixture -> Guardrails -> Render 9:16 MP4 ----------


def test_local_fixture_fetch_and_render_with_attribution_overlay_and_guardrails(tmp_path):
    """Integration test:
    1. Generate a 16s local fixture MP4 (blue frames + audio).
    2. Fetch a 3s segment via `fetch_clip_segment(..., local_fixture_path=...)` -> registers in media library
       with full provenance + SHA-256.
    3. Verify music-only rejection on audio-only fixture via same code path.
    4. Render a playable 9:16 (1080x1920) commentary MP4 with original narration + captions + attribution overlay.
    5. Verify with ffprobe (1080x1920, audio stream, duration) AND Pillow pixel check on extracted frame
       during the sourced clip window that the on-screen attribution card is visibly rendered.
    6. Verify guardrail violations (excerpt > 10s, ratio > 30%, missing narration, missing attribution) are rejected.
    """
    fixture_mp4 = _make_fixture_mp4(tmp_path / "source_fixture.mp4", duration_s=16.0, color="0x081830")
    audio_only = _make_audio_only_mp4(tmp_path / "music_only.mp4", duration_s=4.0)

    # Minimal SQLAlchemy-like fake DB for media-library-backed fetch without needing Postgres here
    tenant_id = uuid.uuid4()
    added: list[object] = []

    class _FakeScalars:
        def all(self):
            return []

    class _FakeDB:
        def scalar(self, stmt):
            return None

        def scalars(self, stmt):
            return _FakeScalars()

        def get(self, model, pk):
            return None

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            added.append(obj)

        def flush(self):
            pass

    cfg = Settings(data_dir=tmp_path / "data")
    fake_db = _FakeDB()

    # Negative: audio-only / music-only clip rejected under default block_music_only
    with pytest.raises(cs.ClipSourcingValidationError, match="block_music_only"):
        cs.fetch_clip_segment(
            fake_db,  # type: ignore[arg-type]
            tenant_id,
            source_url="https://news.example.com/audio-only-track",
            segment_in_ms=0,
            segment_out_ms=3000,
            platform="web_video",
            channel_owner="MusicChannel",
            title="Track",
            license_detected="standard",
            settings=cfg,
            local_fixture_path=audio_only,
            register_upload=False,
        )

    # Positive: fetch bounded 3s segment from the 16s local fixture
    clip_row = cs.fetch_clip_segment(
        fake_db,  # type: ignore[arg-type]
        tenant_id,
        source_url="https://news.example.com/watch?v=breaking42",
        segment_in_ms=2000,
        segment_out_ms=5000,
        platform="youtube",
        channel_owner="FieldReporterNews",
        title="Breaking Rocket Test Clip",
        license_detected="standard",
        has_real_person=True,
        attested_by="tester",
        settings=cfg,
        local_fixture_path=fixture_mp4,
        register_upload=False,
    )
    assert clip_row.use_mode == "fair_use_excerpt"
    assert clip_row.license_detected == "standard"
    assert clip_row.channel_owner == "FieldReporterNews"
    assert clip_row.segment_in_ms == 2000 and clip_row.segment_out_ms == 5000
    assert 2500 <= clip_row.duration_ms <= 3600
    assert len(clip_row.sha256) == 64
    assert clip_row.provenance_json["source_url"] == "https://news.example.com/watch?v=breaking42"
    assert clip_row.provenance_json["channel_owner"] == "FieldReporterNews"
    assert clip_row.provenance_json["fetched_at"]

    # Locate registered clip bytes from the tenant media library
    from video_studio import media_library

    item = media_library.get_media_item(cfg.data_dir, tenant_id, clip_row.media_id)
    media_path = media_library._safe_media_source_path(cfg.data_dir, tenant_id, clip_row.media_id)
    assert item.sha256 == clip_row.sha256
    assert media_path.is_file()

    clip_info = csg.SourcedClipInfo.from_row(clip_row)

    # Guardrail negative checks before render:
    # 1) Missing attribution overlay rejected
    with pytest.raises(cs.ClipSourcingValidationError, match="attribution"):
        cs.render_sourced_clip_commentary_mp4(
            clip_info=clip_info,
            clip_media_path=media_path,
            narration_text="Original commentary explaining the test flight.",
            work_dir=tmp_path / "render_no_attr",
            intro_ms=4000,
            outro_ms=5000,
            include_attribution=False,
            include_narration=True,
        )

    # 2) Missing narration/commentary rejected
    with pytest.raises(cs.ClipSourcingValidationError, match="commentary"):
        cs.render_sourced_clip_commentary_mp4(
            clip_info=clip_info,
            clip_media_path=media_path,
            narration_text="Original commentary",
            work_dir=tmp_path / "render_no_vo",
            intro_ms=4000,
            outro_ms=5000,
            include_attribution=True,
            include_narration=False,
        )

    # 3) Unlicensed ratio > 30% rejected (3s / 5s = 60% > 30%)
    with pytest.raises(cs.ClipSourcingValidationError, match="unlicensed"):
        cs.render_sourced_clip_commentary_mp4(
            clip_info=clip_info,
            clip_media_path=media_path,
            narration_text="Short commentary",
            work_dir=tmp_path / "render_over_ratio",
            intro_ms=1000,
            outro_ms=1000,
            include_attribution=True,
            include_narration=True,
        )

    # Positive render: 4s intro + ~3s sourced clip + 5s outro = ~12s (~25% unlicensed <= 30%)
    out_mp4, verify_summary, validation = cs.render_sourced_clip_commentary_mp4(
        clip_info=clip_info,
        clip_media_path=media_path,
        narration_text="Here is our editorial commentary analyzing the breaking rocket test flight.",
        work_dir=tmp_path / "render_ok",
        intro_ms=4000,
        outro_ms=5000,
        include_attribution=True,
        include_narration=True,
    )
    assert validation.valid is True
    assert out_mp4.is_file() and out_mp4.stat().st_size > 10_000
    assert verify_summary["width"] == 1080
    assert verify_summary["height"] == 1920

    # ffprobe verification: 9:16 1080x1920 H.264 + AAC audio + duration ~12s
    ffprobe = shutil.which("ffprobe")
    assert ffprobe
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(out_mp4)],
        check=True,
        capture_output=True,
    )
    info = json.loads(probe.stdout)
    streams = info["streams"]
    v_stream = next(s for s in streams if s["codec_type"] == "video")
    a_stream = next(s for s in streams if s["codec_type"] == "audio")
    assert int(v_stream["width"]) == 1080 and int(v_stream["height"]) == 1920
    assert a_stream["codec_name"] == "aac"
    dur_s = float(info["format"]["duration"])
    assert 10.5 <= dur_s <= 13.5

    # Frame pixel check during sourced clip window (t=5.5s):
    # The underlying fixture is dark blue (0x081830 => R=8,G=24,B=48).
    # The attribution overlay card & captions add bright high-contrast pixels (>180 luminance) onto the frame!
    frame_img = _extract_frame(out_mp4, tmp_path / "frame_mid.png", t_seconds=5.5)
    assert frame_img.size == (1080, 1920)
    import numpy as np

    arr = np.asarray(frame_img)
    bright_pixels = int(((arr[:, :, 0] > 180) & (arr[:, :, 1] > 180) & (arr[:, :, 2] > 180)).sum())
    assert bright_pixels > 500, f"expected visible attribution/caption overlay pixels, got {bright_pixels}"
