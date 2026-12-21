from __future__ import annotations

import importlib
import shutil
import struct
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio.captions import Cue
from video_studio.db import Batch, ChannelProfile, Job, Tenant, Upload
from video_studio.quotas import PLANS
from video_studio.timeline import Caption, CaptionWord


def _ef() -> Any:
    return importlib.import_module("video_studio.export_formats")


def _synthesize_source_1080x1920_mp4(out_mp4: Path, *, duration_s: float = 3.0, fps: int = 30) -> Path:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None, "ffmpeg must be installed"
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    wav_tmp = out_mp4.with_suffix(".src.wav")

    sr = 48000
    total = int(round(duration_s * sr))
    buf = bytearray(total * 2)
    import math

    for i in range(total):
        t = i / sr
        val = int(round(0.30 * math.sin(2.0 * math.pi * 440.0 * t) * 32767.0))
        struct.pack_into("<h", buf, i * 2, val)

    with wave.open(str(wav_tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))

    try:
        vf = f"testsrc2=s=1080x1920:r={fps}:d={duration_s:.4f},format=yuv420p"
        subprocess.run(
            [
                ffmpeg_exe,
                "-nostdin",
                "-hide_banner",
                "-y",
                "-f",
                "lavfi",
                "-i",
                vf,
                "-i",
                str(wav_tmp),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-t",
                f"{duration_s:.4f}",
                "-threads",
                "2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                str(out_mp4),
            ],
            capture_output=True,
            check=True,
            timeout=90,
        )
    finally:
        wav_tmp.unlink(missing_ok=True)
    return out_mp4


def _grab_frame_rgb(media_path: Path, timestamp_s: float, out_png: Path) -> Image.Image:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{timestamp_s:.4f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with Image.open(out_png) as img:
        return img.convert("RGB")


def test_plan_gate_and_export_options_validation_before_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ef = _ef()
    assert issubclass(ef.ExportPlanRestrictionError, PermissionError)
    assert issubclass(ef.ExportFormatError, RuntimeError)
    assert issubclass(ef.ExportResourceNotFoundError, LookupError)

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess must not run during option/plan validation")

    monkeypatch.setattr(subprocess, "Popen", _forbid_spawn)
    monkeypatch.setattr(subprocess, "run", _forbid_spawn)

    # Free plan: allowed at 30 fps for portrait & portrait45, blocked at 60 fps.
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="portrait", fps=30), PLANS["free"]) == (1080, 1920)
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="portrait45", fps=30), PLANS["free"]) == (1080, 1350)
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="square", fps=30), PLANS["free"]) == (1080, 1080)
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="landscape", fps=30), PLANS["free"]) == (1920, 1080)

    with pytest.raises(ef.ExportPlanRestrictionError):
        ef.validate_export_for_plan(ef.ExportOptions(preset="portrait45", fps=60), PLANS["free"])

    # Paid plans ("pro", "business"): allowed at 60 fps.
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="portrait45", fps=60), PLANS["pro"]) == (1080, 1350)
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="portrait", fps=60), PLANS["business"]) == (1080, 1920)

    # Invalid options rejected with ValueError before any subprocess spawns.
    with pytest.raises(ValueError):
        ef.ExportOptions(fps=24)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ef.ExportOptions(preset="cinema")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ef.ExportOptions(gif_width=541)
    with pytest.raises(ValueError):
        ef.ExportOptions(gif_fps=0)
    with pytest.raises(ValueError):
        ef.ExportOptions(chroma_hex="#00FF00;nullsrc")


def test_portrait45_60fps_mp4_and_palette_gif_exports(tmp_path: Path) -> None:
    ef = _ef()
    src_mp4 = _synthesize_source_1080x1920_mp4(tmp_path / "src_3s.mp4", duration_s=3.0, fps=30)

    # Free plan blocked on render_export_preset_mp4 with fps=60
    with pytest.raises(ef.ExportPlanRestrictionError):
        ef.render_export_preset_mp4(
            src_mp4,
            tmp_path / "blocked.mp4",
            options=ef.ExportOptions(preset="portrait45", fps=60),
            plan=PLANS["free"],
        )

    out_p45 = tmp_path / "output_portrait45.mp4"
    rep_mp4 = ef.render_export_preset_mp4(
        src_mp4,
        out_p45,
        options=ef.ExportOptions(preset="portrait45", fps=60),
        plan=PLANS["pro"],
    )
    assert rep_mp4.output_path == out_p45
    assert rep_mp4.width == 1080
    assert rep_mp4.height == 1350
    assert rep_mp4.r_frame_rate == "60/1"
    assert 178 <= rep_mp4.nb_frames <= 182
    assert rep_mp4.video_codec == "h264"
    assert rep_mp4.pix_fmt == "yuv420p"
    assert rep_mp4.audio_codec == "aac"
    assert abs(rep_mp4.duration_ms - 3000) <= 150
    assert rep_mp4.size_bytes > 5000

    # Export palette GIF from the 1080x1350 MP4 (540x674..676 @ 12 fps)
    out_gif = tmp_path / "preview.gif"
    rep_gif = ef.render_gif_export(out_p45, out_gif, width=540, fps=12)
    assert rep_gif.output_path == out_gif
    assert rep_gif.video_codec == "gif"
    assert rep_gif.width == 540
    assert rep_gif.height in (674, 675, 676)
    assert rep_gif.nb_frames >= 30
    assert rep_gif.size_bytes > 1000


def test_captions_vtt_and_greenscreen_captions_mp4_render(tmp_path: Path) -> None:
    ef = _ef()
    captions = [
        Caption(
            text="Fast & clean <cuts>",
            start_ms=200,
            duration_ms=1100,
            words=[
                CaptionWord(text="Fast", start_ms=200, end_ms=500),
                CaptionWord(text="&", start_ms=520, end_ms=700),
                CaptionWord(text="clean", start_ms=720, end_ms=1000),
                CaptionWord(text="<cuts>", start_ms=1020, end_ms=1300),
            ],
        ),
        Caption(
            text="Ready for chroma key!",
            start_ms=1500,
            duration_ms=1200,
            words=[
                CaptionWord(text="Ready", start_ms=1500, end_ms=1850),
                CaptionWord(text="for", start_ms=1870, end_ms=2100),
                CaptionWord(text="chroma", start_ms=2120, end_ms=2400),
                CaptionWord(text="key!", start_ms=2420, end_ms=2700),
            ],
        ),
    ]

    vtt_std = tmp_path / "captions.vtt"
    ef.write_captions_vtt(captions, vtt_std, include_word_timings=False)
    std_text = vtt_std.read_text(encoding="utf-8")
    assert std_text.startswith("WEBVTT\n\n")
    assert "00:00:00.200 --> 00:00:01.300" in std_text
    assert "Fast &amp; clean &lt;cuts&gt;" in std_text

    vtt_words = tmp_path / "captions_words.vtt"
    ef.write_captions_vtt(captions, vtt_words, include_word_timings=True)
    words_text = vtt_words.read_text(encoding="utf-8")
    assert words_text.startswith("WEBVTT\n\n")
    assert "<00:00:00.200><c>Fast</c>" in words_text
    assert "&amp;" in words_text and "&lt;cuts&gt;" in words_text

    # Also verify Cue inputs work directly with write_captions_vtt.
    cue_vtt = tmp_path / "cue.vtt"
    ef.write_captions_vtt([Cue("Hello VTT", 0, 900)], cue_vtt)
    assert "00:00:00.000 --> 00:00:00.900" in cue_vtt.read_text(encoding="utf-8")

    # Green-screen (#00FF00) caption-only MP4 at portrait45 (1080x1350 @ 30fps)
    gs_mp4 = tmp_path / "captions_greenscreen.mp4"
    rep_gs = ef.render_greenscreen_captions_mp4(
        captions,
        gs_mp4,
        duration_ms=3000,
        options=ef.ExportOptions(preset="portrait45", fps=30, chroma_hex="#00FF00"),
        plan=PLANS["pro"],
    )
    assert rep_gs.width == 1080
    assert rep_gs.height == 1350
    assert rep_gs.r_frame_rate == "30/1"
    assert rep_gs.video_codec == "h264"
    assert rep_gs.audio_codec == "aac"
    assert abs(rep_gs.duration_ms - 3000) <= 150

    frame_rgb = _grab_frame_rgb(gs_mp4, 0.80, tmp_path / "gs_cue.png")
    assert frame_rgb.size == (1080, 1350)
    corner = frame_rgb.getpixel((40, 40))
    assert corner[1] > 200 and corner[0] < 45 and corner[2] < 45, f"expected pure chroma green, got {corner}"

    # Caption region around y_ratio=0.72 (~972px on 1350h) must have crisp white glyphs + dark stroke pixels
    cap_band = frame_rgb.crop((80, 860, 1000, 1090)).tobytes()
    white_px = sum(
        1 for i in range(0, len(cap_band), 3) if cap_band[i] > 220 and cap_band[i + 1] > 220 and cap_band[i + 2] > 220
    )
    black_stroke_px = sum(
        1 for i in range(0, len(cap_band), 3) if cap_band[i] < 30 and cap_band[i + 1] < 30 and cap_band[i + 2] < 30
    )
    assert white_px >= 150, f"expected white glyph pixels on chroma green, got {white_px}"
    assert black_stroke_px >= 100, f"expected black stroke pixels around glyphs, got {black_stroke_px}"


def test_tenant_export_manifest_isolation_env_scrub_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ef = _ef()
    monkeypatch.setenv("DUMMY_SECRET_CANARY", "secret-export-789")
    scrubbed = ef._scrubbed_env()
    assert "DUMMY_SECRET_CANARY" not in scrubbed
    assert set(scrubbed).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})

    env_exe = shutil.which("env")
    assert env_exe is not None
    proc = ef._run_media_cmd([env_exe], timeout_s=10)
    child_keys = {line.partition("=")[0] for line in proc.stdout.splitlines() if "=" in line}
    assert "DUMMY_SECRET_CANARY" not in child_keys

    with pytest.raises(ef.ExportFormatError):
        ef.render_export_preset_mp4(
            tmp_path / "missing.mp4",
            tmp_path / "out.mp4",
            options=ef.ExportOptions(),
            plan=PLANS["pro"],
        )
    with pytest.raises(ef.ExportFormatError):
        ef.render_gif_export(tmp_path / "missing.mp4", tmp_path / "out.gif")

    engine = create_engine("sqlite:///:memory:")
    for tbl in (
        Tenant.__table__,
        Batch.__table__,
        Upload.__table__,
        ChannelProfile.__table__,
        Job.__table__,
    ):
        tbl.create(engine)

    tenant_a_id = uuid.uuid4()
    tenant_b_id = uuid.uuid4()
    job_a_id = uuid.uuid4()
    job_b_id = uuid.uuid4()

    storage_root = tmp_path / "storage"
    job_a_dir = storage_root / str(tenant_a_id) / "jobs" / str(job_a_id)
    job_b_dir = storage_root / str(tenant_b_id) / "jobs" / str(job_b_id)
    job_a_dir.mkdir(parents=True, exist_ok=True)
    job_b_dir.mkdir(parents=True, exist_ok=True)

    (job_a_dir / "output.mp4").write_bytes(b"mp4")
    (job_a_dir / "output_portrait45.mp4").write_bytes(b"mp4-45")
    (job_a_dir / "captions.vtt").write_text("WEBVTT\n\n", encoding="utf-8")
    (job_a_dir / "preview.gif").write_bytes(b"GIF89a")
    (job_a_dir / "captions_greenscreen.mp4").write_bytes(b"gs")
    secret_b = job_b_dir / "output.mp4"
    secret_b.write_bytes(b"tenant-b-secret")

    with Session(engine) as session:
        session.add_all(
            [
                Tenant(id=tenant_a_id, name="Tenant A", plan="pro"),
                Tenant(id=tenant_b_id, name="Tenant B", plan="pro"),
                Job(id=job_a_id, tenant_id=tenant_a_id, topic="Export A"),
                Job(id=job_b_id, tenant_id=tenant_b_id, topic="Export B"),
            ]
        )
        session.commit()

        files_a = ef.list_tenant_export_files(storage_root, tenant_a_id, job_a_id, session=session)
        assert set(files_a) == {
            "output.mp4",
            "output_portrait45.mp4",
            "captions.vtt",
            "preview.gif",
            "captions_greenscreen.mp4",
        }
        assert files_a["captions.vtt"] == (job_a_dir / "captions.vtt").resolve()

        # Cross-tenant job_id -> 404 ExportResourceNotFoundError
        with pytest.raises(ef.ExportResourceNotFoundError):
            ef.resolve_tenant_export_dir(storage_root, tenant_a_id, job_b_id, session=session)
        with pytest.raises(ef.ExportResourceNotFoundError):
            ef.list_tenant_export_files(storage_root, tenant_a_id, job_b_id, session=session)

        # Missing job_id -> 404 ExportResourceNotFoundError
        with pytest.raises(ef.ExportResourceNotFoundError):
            ef.resolve_tenant_export_dir(storage_root, tenant_a_id, uuid.uuid4(), session=session)

        # Relative ../ traversal & NUL/absolute path checks via subpath -> ExportResourceNotFoundError
        for bad_sub in ("../other/output.mp4", "../../outside.mp4", "bad\x00.mp4", str(secret_b)):
            with pytest.raises(ef.ExportResourceNotFoundError):
                ef.resolve_tenant_export_dir(
                    storage_root,
                    tenant_a_id,
                    job_a_id,
                    session=session,
                    subpath=bad_sub,
                )

        # Symlink escape inside job_a_dir pointing to tenant_b's file -> ExportResourceNotFoundError
        (job_a_dir / "captions.srt").symlink_to(secret_b)
        with pytest.raises(ef.ExportResourceNotFoundError):
            ef.list_tenant_export_files(storage_root, tenant_a_id, job_a_id, session=session)


def test_silent_video_source_aac_synthesis_and_bool_fps_guard(tmp_path: Path) -> None:
    ef = _ef()
    with pytest.raises(ValueError):
        ef.ExportOptions(fps=True)  # type: ignore[arg-type]

    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    silent_src = tmp_path / "video_only.mp4"
    subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1080x1920:r=30:d=1.5,format=yuv420p",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            str(silent_src),
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    src_probe = ef.probe_export(silent_src)
    assert src_probe.audio_codec is None

    out_sq = tmp_path / "output_square.mp4"
    rep_sq = ef.render_export_preset_mp4(
        silent_src,
        out_sq,
        options=ef.ExportOptions(preset="square", fps=30),
        plan=PLANS["free"],
    )
    assert rep_sq.width == 1080
    assert rep_sq.height == 1080
    assert rep_sq.r_frame_rate == "30/1"
    assert rep_sq.video_codec == "h264"
    assert rep_sq.audio_codec == "aac"
    assert abs(rep_sq.duration_ms - 1500) <= 150


def test_cue_word_timings_and_greenscreen_explicit_audio(tmp_path: Path) -> None:
    ef = _ef()
    cue_with_words = Cue(
        text="Ship <now> & fast",
        start_ms=100,
        duration_ms=900,
        words=(("Ship", 100, 350), ("<now>", 360, 650), ("&", 660, 800), ("fast", 810, 1000)),
    )
    vtt_out = tmp_path / "cue_words.vtt"
    ef.write_captions_vtt([cue_with_words], vtt_out, include_word_timings=True)
    rendered_vtt = vtt_out.read_text(encoding="utf-8")
    assert "<00:00:00.360><c>&lt;now&gt;</c>" in rendered_vtt
    assert "<00:00:00.660><c>&amp;</c>" in rendered_vtt

    wav_path = tmp_path / "voice.wav"
    sr = 48000
    samples = struct.pack(f"<{sr}h", *([1200] * (sr // 2) + [-1200] * (sr // 2)))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples)

    gs_out = tmp_path / "gs_with_audio.mp4"
    rep = ef.render_greenscreen_captions_mp4(
        [],
        gs_out,
        duration_ms=1000,
        options=ef.ExportOptions(preset="landscape", fps=30, chroma_hex="#00FF00"),
        plan=PLANS["free"],
        audio_path=wav_path,
    )
    assert (rep.width, rep.height) == (1920, 1080)
    assert rep.audio_codec == "aac"
    assert abs(rep.duration_ms - 1000) <= 150


def test_resolution_dimensions_and_plan_gating_unit() -> None:
    ef = _ef()

    # Exact even aspect-preserving dimensions across all presets and tiers
    assert ef.resolve_export_dimensions("vertical", "1080p") == (1080, 1920)
    assert ef.resolve_export_dimensions("vertical", "1440p") == (1440, 2560)
    assert ef.resolve_export_dimensions("vertical", "2160p") == (2160, 3840)
    assert ef.resolve_export_dimensions("portrait45", "1440p") == (1440, 1800)
    assert ef.resolve_export_dimensions("portrait45", "2160p") == (2160, 2700)
    assert ef.resolve_export_dimensions("square", "1440p") == (1440, 1440)
    assert ef.resolve_export_dimensions("square", "2160p") == (2160, 2160)
    assert ef.resolve_export_dimensions("landscape", "1440p") == (2560, 1440)
    assert ef.resolve_export_dimensions("landscape", "2160p") == (3840, 2160)
    assert ef.resolve_export_dimensions("landscape", "4K") == (3840, 2160)
    assert ef.resolve_export_dimensions("vertical", "2k") == (1440, 2560)

    # Free: 1080p allowed, 1440p and 2160p rejected
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="vertical", resolution="1080p"), PLANS["free"]) == (
        1080,
        1920,
    )
    for denied in ("1440p", "2160p"):
        with pytest.raises(ef.ExportPlanRestrictionError, match=denied):
            ef.validate_export_for_plan(ef.ExportOptions(preset="vertical", resolution=denied), PLANS["free"])

    # Pro: 1080p and 1440p (2K) allowed, 2160p (4K) rejected
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="landscape", resolution="1440p"), PLANS["pro"]) == (
        2560,
        1440,
    )
    assert ef.validate_export_for_plan(ef.ExportOptions(preset="vertical", resolution="2k"), PLANS["pro"]) == (
        1440,
        2560,
    )
    with pytest.raises(ef.ExportPlanRestrictionError, match="2160p"):
        ef.validate_export_for_plan(ef.ExportOptions(preset="landscape", resolution="2160p"), PLANS["pro"])

    # Business: 1080p, 1440p, and 2160p (4K) all allowed
    assert ef.validate_export_for_plan(
        ef.ExportOptions(preset="landscape", resolution="4k", fps=60), PLANS["business"]
    ) == (3840, 2160)
    assert ef.validate_export_for_plan(
        ef.ExportOptions(preset="vertical", resolution="2160p", fps=30), PLANS["business"]
    ) == (2160, 3840)

    # Invalid resolution rejected
    with pytest.raises(ValueError):
        ef.ExportOptions(preset="vertical", resolution="8k")

    # Capabilities matrix reflects plan limits
    free_caps = ef.export_capabilities_for_plan(PLANS["free"])
    assert free_caps["allowed_resolutions"] == ["1080p"]
    assert free_caps["presets"]["landscape"]["2160p"]["allowed"] is False

    pro_caps = ef.export_capabilities_for_plan(PLANS["pro"])
    assert pro_caps["allowed_resolutions"] == ["1080p", "1440p"]
    assert pro_caps["max_video_seconds"] == 600
    assert pro_caps["presets"]["vertical"]["1440p"] == {"width": 1440, "height": 2560, "allowed": True}
    assert pro_caps["presets"]["vertical"]["2160p"]["allowed"] is False

    biz_caps = ef.export_capabilities_for_plan(PLANS["business"])
    assert biz_caps["allowed_resolutions"] == ["1080p", "1440p", "2160p"]
    assert biz_caps["max_video_seconds"] == 1800
    assert biz_caps["presets"]["landscape"]["2160p"] == {"width": 3840, "height": 2160, "allowed": True}


@pytest.mark.render
def test_render_export_preset_mp4_4k_uhd_ffprobe(tmp_path: Path) -> None:
    ef = _ef()
    src = _synthesize_source_1080x1920_mp4(tmp_path / "src_1080.mp4", duration_s=1.5, fps=30)

    # Pro cannot render 4K
    with pytest.raises(ef.ExportPlanRestrictionError, match="2160p"):
        ef.render_export_preset_mp4(
            src,
            tmp_path / "denied_4k.mp4",
            options=ef.ExportOptions(preset="vertical", resolution="2160p", fps=30),
            plan=PLANS["pro"],
        )

    # Business renders 4K vertical (2160x3840) verified by ffprobe
    out_4k = tmp_path / "out_4k_vertical.mp4"
    rep = ef.render_export_preset_mp4(
        src,
        out_4k,
        options=ef.ExportOptions(preset="vertical", resolution="2160p", fps=30),
        plan=PLANS["business"],
    )
    assert (rep.width, rep.height) == (2160, 3840)
    assert rep.video_codec == "h264"
    assert rep.pix_fmt == "yuv420p"
    assert rep.audio_codec == "aac"
    assert rep.r_frame_rate == "30/1"
    assert abs(rep.duration_ms - 1500) <= 150
