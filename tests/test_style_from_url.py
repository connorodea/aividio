"""Unit & fixture-MP4 tests for Style-from-URL fetch, parallel analyzers, synthesizer, and preview render.

Mocks all network/yt-dlp calls. Runs analysis against a locally generated fixture MP4 with
known cut rate (15 cuts/min), 9:16 resolution, burned-in uppercase yellow captions, and a
120 BPM percussive click track, asserting measured values within tolerance and verifying a
round-trip 10-15 s sample MP4 via ffprobe.
"""

from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import uuid
import wave
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image, ImageDraw, ImageFont

from video_studio import style_from_url, style_from_url_analyzer, style_from_url_synthesizer
from video_studio.config import Settings
from video_studio.intel import profile as ref_profile
from video_studio.providers.base import ProviderError
from video_studio.render import FONT_PATH, probe
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY, Provenance


def _make_known_fixture_mp4(work_dir: Path, *, duration_s: float = 12.0, bpm: float = 120.0) -> Path:
    """Create a local 12s 9:16 540x960@30fps MP4 with known cuts (3s, 6s, 9s), yellow captions, and 120 BPM clicks."""
    work_dir.mkdir(parents=True, exist_ok=True)
    w, h = 540, 960
    # Four visually distinct high-contrast scenes (3s each -> 3 interior cuts -> 15 cuts/min, median 3.0s)
    scenes = [
        ((15, 25, 65), "HOOK FAST NOW", "100% READY"),
        ((230, 220, 200), "BUILD CLEAR PACE", ""),
        ((20, 45, 30), "KEEP BOLD TEXT", ""),
        ((235, 200, 215), "SUBSCRIBE TODAY", "FOLLOW NOW"),
    ]
    font_cap = ImageFont.truetype(str(FONT_PATH), 46)
    font_top = ImageFont.truetype(str(FONT_PATH), 34)

    seg_paths: list[Path] = []
    seg_dur = duration_s / len(scenes)
    for idx, (bg_rgb, cap_text, top_text) in enumerate(scenes):
        img = Image.new("RGB", (w, h), bg_rgb)
        draw = ImageDraw.Draw(img)
        # Distinct geometric block so ffmpeg scene-change score is >0.5 at every cut
        accent = ((bg_rgb[0] + 130) % 255, (bg_rgb[1] + 90) % 255, (bg_rgb[2] + 160) % 255)
        draw.rectangle([40 + idx * 45, 160 + idx * 60, 260 + idx * 45, 420 + idx * 60], fill=accent)

        if top_text:
            draw.rectangle([40, 80, w - 40, 145], fill=(10, 10, 10))
            draw.text((w // 2, 112), top_text, font=font_top, fill=(255, 255, 255), anchor="mm")

        # Burned-in uppercase yellow caption on dark box at y_ratio = 0.72 (3 words per line)
        cy = int(h * 0.72)
        draw.rounded_rectangle([30, cy - 42, w - 30, cy + 42], radius=14, fill=(10, 10, 10))
        draw.text((w // 2, cy), cap_text, font=font_cap, fill=(255, 230, 0), anchor="mm")

        png_path = work_dir / f"scene_{idx}.png"
        img.save(png_path, format="PNG")
        seg_mp4 = work_dir / f"seg_{idx}.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-loop",
                "1",
                "-framerate",
                "30",
                "-t",
                f"{seg_dur:.3f}",
                "-i",
                str(png_path),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(seg_mp4),
            ],
            check=True,
        )
        seg_paths.append(seg_mp4)

    # Synthesize crisp 120 BPM click track (22050 Hz mono WAV)
    sr = 22050
    n_samples = int(round(duration_s * sr))
    period = 60.0 / bpm
    raw = bytearray()
    for i in range(n_samples):
        t = i / sr
        phase = t % period
        click = 0.85 * math.exp(-phase * 55.0) * math.sin(2.0 * math.pi * 1100.0 * phase) if phase < 0.08 else 0.0
        bed = 0.04 * math.sin(2.0 * math.pi * 180.0 * t)
        val = max(-0.95, min(0.95, click + bed))
        raw.extend(struct.pack("<h", int(val * 32767)))
    wav_path = work_dir / "clicks.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(raw))

    concat_list = work_dir / "concat.txt"
    concat_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in seg_paths) + "\n", encoding="utf-8")
    out_mp4 = work_dir / "fixture_known.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-i",
            str(wav_path),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(out_mp4),
        ],
        check=True,
    )
    return out_mp4


def test_validate_url_ssrf_and_platform_canonicalization(monkeypatch: pytest.MonkeyPatch) -> None:
    canon, plat = style_from_url.validate_style_source_url("https://youtu.be/dQw4w9WgXcQ?si=secret")
    assert canon == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert plat == "youtube"

    canon_tt, plat_tt = style_from_url.validate_style_source_url("https://www.tiktok.com/@creator/video/1234567890")
    assert plat_tt == "tiktok" and canon_tt.endswith("/1234567890")

    # Reject non-HTTPS direct URLs, credentials, and loopback/private SSRF targets
    with pytest.raises(style_from_url.StyleFromUrlError):
        style_from_url.validate_style_source_url("http://example.com/video.mp4")
    with pytest.raises(style_from_url.StyleFromUrlError):
        style_from_url.validate_style_source_url("https://user:pass@example.com/video.mp4")

    monkeypatch.setattr(
        "video_studio.providers.netguard.public_addresses",
        mock.Mock(side_effect=ProviderError("refusing non-public address", retryable=False)),
    )
    with pytest.raises(style_from_url.StyleFromUrlError, match="SSRF"):
        style_from_url.validate_style_source_url("https://127.0.0.1/video.mp4", check_dns=True)


def test_fetch_retries_on_429_and_403_and_falls_back_to_partial(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, signing_secret="test-secret-0123456789abcdef0123")
    tenant_id = uuid.uuid4()
    style_id = uuid.uuid4()
    sleeps: list[float] = []

    class Flaky429Provider:
        name = "flaky"

        def __init__(self) -> None:
            self.calls = 0

        def fetch_profile_media(self, url: str, work_dir: Path) -> ref_profile.FetchedProfileMedia:
            self.calls += 1
            if self.calls == 1:
                raise ProviderError("HTTP Error 429: Too Many Requests", retryable=True)
            raise ProviderError("HTTP Error 403: Forbidden", retryable=True)

    thumb = tmp_path / "thumb.jpg"
    Image.new("RGB", (160, 280), (40, 80, 140)).save(thumb, format="JPEG")

    def fake_fallback(url: str, scratch: Path, js_runtime: str | None):
        return (
            {
                "title": "Fallback Video",
                "channel": "Creator Lab",
                "duration": 45.0,
                "chapters": [{"start_time": 0, "title": "Hook"}, {"start_time": 10, "title": "Body"}],
            },
            "Here is how we build fast short videos. Subscribe today for more.",
            [str(thumb)],
        )

    provider = Flaky429Provider()
    artifact = style_from_url.fetch_reference_media(
        url="https://www.youtube.com/watch?v=abc123XYZ",
        tenant_id=tenant_id,
        style_job_id=style_id,
        settings=settings,
        provider=provider,
        max_retries=3,
        backoff_base_s=1.0,
        sleep_fn=sleeps.append,
        metadata_fallback_fn=fake_fallback,
    )
    assert provider.calls == 3
    assert sleeps == [1.0, 2.0]
    assert artifact.completeness == "partial"
    assert artifact.video_path is None
    assert artifact.provenance == REFERENCE_ANALYSIS_ONLY
    assert "403" in (artifact.fallback_reason or "")
    assert artifact.title == "Fallback Video"
    assert len(artifact.thumbnail_paths) == 1

    # Partial profile analysis + synthesis keeps unmeasured fields at canonical defaults and flags them
    measured = style_from_url_analyzer.run_parallel_analysis(artifact, settings)
    assert measured["completeness"] == "partial"
    assert measured["pacing"]["measured"] is False
    assert measured["narration"]["measured"] is True
    assert measured["color"]["measured"] is True  # measured from fallback thumbnail!

    draft, report = style_from_url_synthesizer.synthesize_template_and_report(measured, requested_name="Fallback Look")
    assert report.completeness == "partial"
    assert "tail_ms" in report.unmeasured_defaults
    assert "motion_pattern" in report.unmeasured_defaults
    assert "transition" in report.unmeasured_defaults
    assert draft["name"] == "Fallback Look"
    # Analysis-only provenance can never pass renderable check
    with pytest.raises(ValueError, match="reference-analysis-only"):
        Provenance(source=REFERENCE_ANALYSIS_ONLY, license=REFERENCE_ANALYSIS_ONLY).require_renderable()


def test_ttl_scratch_sweep_deletes_expired_media(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    tenant_id = uuid.uuid4()
    style_id = uuid.uuid4()
    scratch = style_from_url.style_scratch_dir(settings, tenant_id, style_id)
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / "media.mp4").write_bytes(b"temporary-analysis-bytes")
    (scratch / ".ttl.json").write_text(
        json.dumps({"style_job_id": str(style_id), "expires_epoch": 1.0}),
        encoding="utf-8",
    )
    removed = style_from_url.sweep_expired_scratch(settings)
    assert removed == 1
    assert not scratch.exists()


def test_parallel_analysis_on_local_fixture_mp4_and_roundtrip_sample_render(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe required for fixture MP4 analysis test")

    settings = Settings(data_dir=tmp_path / "data")
    fixture_mp4 = _make_known_fixture_mp4(tmp_path / "fixture", duration_s=12.0, bpm=120.0)
    captions = (
        "Hook fast now with clear pacing and bold text. "
        "Keep every shot crisp across four scenes so viewers stay engaged. "
        "Subscribe today for more template ideas."
    )
    provider = ref_profile.OfflineProfileMediaProvider(fixture_mp4, captions_text=captions)
    tenant_id = uuid.uuid4()
    style_id = uuid.uuid4()

    artifact = style_from_url.fetch_reference_media(
        url="https://www.youtube.com/watch?v=fixture001",
        tenant_id=tenant_id,
        style_job_id=style_id,
        settings=settings,
        provider=provider,
    )
    assert artifact.completeness == "full"
    assert artifact.video_path is not None

    agent_events: list[str] = []
    measured = style_from_url_analyzer.run_parallel_analysis(
        artifact,
        settings,
        on_agent_progress=lambda ag, _msg, _f: agent_events.append(ag),
    )
    assert {"pacing_motion", "audio_music_sfx", "parallel_inspectors", "hook_structure_cta"} <= set(agent_events)

    # Assert geometry & cut rate within tolerance (12s, 3 cuts -> 15.0 cuts/min, median shot ~3.0s)
    assert measured["geometry"]["measured"] is True
    assert measured["geometry"]["width"] == 540 and measured["geometry"]["height"] == 960
    assert measured["geometry"]["aspect_ratio"] == "9:16"
    assert measured["pacing"]["measured"] is True
    assert 12.0 <= measured["pacing"]["cuts_per_min"] <= 18.0
    assert 2.5 <= measured["pacing"]["shot_lengths"]["median"] <= 3.5

    # Assert BPM within tolerance around 120 BPM
    assert measured["audio"]["measured"] is True
    assert measured["audio"]["bpm"] is not None
    assert 112.0 <= measured["audio"]["bpm"] <= 128.0

    # Assert narration WPM measured from captions
    assert measured["narration"]["measured"] is True
    assert measured["narration"]["word_count"] > 15
    assert measured["narration"]["wpm"] > 80.0

    # Assert color palette measured
    assert measured["color"]["measured"] is True
    assert len(measured["color"]["palette_hexes"]) >= 3

    # Assert OCR captions measured if tesseract is available
    if shutil.which("tesseract"):
        assert measured["captions"]["measured"] is True
        assert 0.62 <= measured["captions"]["position_y_ratio"] <= 0.82
        assert measured["captions"]["case"] == "uppercase"
        assert 2.0 <= measured["captions"]["words_per_line"] <= 4.5

    # Assert CTA detected
    assert measured["cta"]["detected"] is True

    # Synthesize custom template draft + citations + storyboard skeleton + report
    draft, report = style_from_url_synthesizer.synthesize_template_and_report(
        measured,
        requested_name="Fixture Punchy Style",
        style_job_id=style_id,
    )
    assert draft["id"] == "fixture-punchy-style"
    assert draft["name"] == "Fixture Punchy Style"
    assert 130 <= draft["tts_words_per_minute"] <= 200
    assert len(report.field_citations) >= 10
    assert len(report.storyboard_skeleton) >= 3
    assert "# Style Report: Fixture Punchy Style" in report.report_markdown
    assert report.format_profile is not None

    # Clean up scratch before preview render to prove preview NEVER uses reference footage
    style_from_url.cleanup_scratch(style_from_url.style_scratch_dir(settings, tenant_id, style_id), reason="test")
    assert not style_from_url.style_scratch_dir(settings, tenant_id, style_id).exists()

    # Round-trip preview render: deterministic PNG + playable 12s 1080x1920 H.264/AAC MP4 (ffprobe verified)
    preview_out = style_from_url_synthesizer.render_style_preview(
        draft,
        measured,
        report.storyboard_skeleton,
        tmp_path / "preview_out",
        sample_duration_s=12.0,
    )
    png_path = Path(preview_out["preview_png_path"])
    mp4_path = Path(preview_out["sample_mp4_path"])
    assert png_path.is_file() and png_path.stat().st_size > 1000
    assert mp4_path.is_file() and mp4_path.stat().st_size > 5000

    probed = probe(mp4_path)
    v_streams = [s for s in probed["streams"] if s["codec_type"] == "video"]
    a_streams = [s for s in probed["streams"] if s["codec_type"] == "audio"]
    assert len(v_streams) == 1 and len(a_streams) == 1
    assert v_streams[0]["width"] == 1080 and v_streams[0]["height"] == 1920
    assert v_streams[0]["codec_name"] == "h264" and v_streams[0]["pix_fmt"] == "yuv420p"
    assert a_streams[0]["codec_name"] == "aac"
    dur = float(probed["format"]["duration"])
    assert 11.5 <= dur <= 12.5
