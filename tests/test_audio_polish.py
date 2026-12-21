from __future__ import annotations

import importlib
import json
import math
import os
import shutil
import stat
import struct
import subprocess
import uuid
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio.db import Batch, ChannelProfile, Job, Tenant, Upload, UploadStatus


def _ap() -> Any:
    return importlib.import_module("video_studio.audio_polish")


def _write_speech_like_wav(
    path: Path,
    *,
    duration_s: float = 4.5,
    sample_rate: int = 48000,
    peak_amplitude: float = 0.25,
    drive: float = 1.0,
) -> Path:
    """Synthesize a voiced multi-harmonic speech-cadence WAV for deterministic EBU R128 gating."""
    total_frames = int(round(duration_s * sample_rate))
    buf = bytearray(total_frames * 2)
    f0 = 165.0
    for idx in range(total_frames):
        t = idx / sample_rate
        syllable_env = 0.55 + 0.45 * math.sin(2.0 * math.pi * 3.2 * t) ** 2
        harmonic_sum = (
            1.00 * math.sin(2.0 * math.pi * f0 * t)
            + 0.62 * math.sin(2.0 * math.pi * (2.0 * f0) * t + 0.3)
            + 0.38 * math.sin(2.0 * math.pi * (3.0 * f0) * t + 0.7)
            + 0.22 * math.sin(2.0 * math.pi * (5.0 * f0) * t + 1.1)
            + 0.14 * math.sin(2.0 * math.pi * 1100.0 * t)
        ) / 2.36
        driven = math.tanh(drive * harmonic_sum) if drive > 1.0 else harmonic_sum
        sample = max(-0.99, min(0.99, peak_amplitude * syllable_env * driven))
        struct.pack_into("<h", buf, idx * 2, int(round(sample * 32767.0)))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def _write_silence_wav(path: Path, *, duration_s: float = 4.5, sample_rate: int = 48000) -> Path:
    total_frames = int(round(duration_s * sample_rate))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * total_frames)
    return path


def _write_noisy_speech_wav(path: Path, *, duration_s: float = 4.4, sample_rate: int = 48000) -> Path:
    """Alternates broadband noise-only intervals [0..1.0), [2.2..3.2) with voiced speech+noise."""
    total_frames = int(round(duration_s * sample_rate))
    buf = bytearray(total_frames * 2)
    lcg = 2463534242
    for idx in range(total_frames):
        t = idx / sample_rate
        lcg = (1103515245 * lcg + 12345) & 0x7FFFFFFF
        white = ((lcg / 0x3FFFFFFF) - 1.0) * 0.085
        voiced = 0.0
        if (1.0 <= t < 2.2) or (3.2 <= t < duration_s):
            voiced = (
                0.34 * math.sin(2.0 * math.pi * 190.0 * t)
                + 0.21 * math.sin(2.0 * math.pi * 380.0 * t)
                + 0.12 * math.sin(2.0 * math.pi * 760.0 * t)
            )
        sample = max(-0.99, min(0.99, voiced + white))
        struct.pack_into("<h", buf, idx * 2, int(round(sample * 32767.0)))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def _rms_dbfs_window(path: Path, start_s: float, end_s: float) -> float:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        nch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    mono = samples[::nch]
    lo = max(0, int(start_s * sr))
    hi = min(len(mono), int(end_s * sr))
    window = mono[lo:hi]
    assert window, "empty audio window"
    mean_sq = sum((s / 32768.0) ** 2 for s in window) / len(window)
    if mean_sq <= 1e-12:
        return -120.0
    return 10.0 * math.log10(mean_sq)


def _ffprobe_json(media_path: Path) -> dict[str, Any]:
    exe = shutil.which("ffprobe")
    assert exe is not None, "ffprobe must be installed"
    proc = subprocess.run(
        [
            exe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def test_quiet_and_hot_wavs_normalize_within_14_lufs_and_update_verify_json(tmp_path: Path) -> None:
    ap = _ap()
    quiet_in = _write_speech_like_wav(tmp_path / "quiet.wav", duration_s=4.5, peak_amplitude=0.08)
    hot_in = _write_speech_like_wav(tmp_path / "hot.wav", duration_s=4.5, peak_amplitude=0.95, drive=3.2)

    quiet_before = ap.measure_loudness(quiet_in)
    hot_before = ap.measure_loudness(hot_in)
    assert not quiet_before.is_silent
    assert not hot_before.is_silent
    assert quiet_before.input_i < -22.0
    assert hot_before.input_i > -10.0
    assert not quiet_before.within_tolerance(-14.0, 1.0)
    assert not hot_before.within_tolerance(-14.0, 1.0)

    quiet_out = tmp_path / "quiet_norm.wav"
    quiet_res = ap.normalize_loudness(quiet_in, quiet_out)
    assert quiet_res.passed is True
    assert quiet_res.after.within_tolerance(-14.0, 1.0)
    assert -15.0 <= quiet_res.after.input_i <= -13.0

    # Also prove atomic in-place normalization (src_path == dst_path) works safely.
    hot_inplace = tmp_path / "hot_inplace.wav"
    shutil.copy2(hot_in, hot_inplace)
    hot_res = ap.normalize_loudness(hot_inplace, hot_inplace)
    assert hot_res.passed is True
    assert hot_res.after.within_tolerance(-14.0, 1.0)
    assert -15.0 <= hot_res.after.input_i <= -13.0

    verify_path = tmp_path / "verify.json"
    verify_path.write_text(json.dumps({"stage": "render", "frames_checked": 135}), encoding="utf-8")
    merged = ap.update_verify_json(verify_path, quiet_res)
    assert merged["stage"] == "render"
    assert merged["frames_checked"] == 135
    ln = merged["loudnorm"]
    assert ln["target_lufs"] == pytest.approx(-14.0)
    assert ln["tolerance_lu"] == pytest.approx(1.0)
    assert ln["measured_input_i_lufs"] == pytest.approx(quiet_res.before.input_i)
    assert -15.0 <= ln["measured_output_i_lufs"] <= -13.0
    assert math.isfinite(ln["output_true_peak_dbtp"])
    assert math.isfinite(ln["output_lra_lu"])
    assert ln["is_silent"] is False
    assert ln["within_tolerance"] is True

    persisted = json.loads(verify_path.read_text(encoding="utf-8"))
    assert persisted == merged


def test_digital_silence_handled_cleanly_without_nan_or_crash(tmp_path: Path) -> None:
    ap = _ap()
    silent_in = _write_silence_wav(tmp_path / "silence.wav", duration_s=4.5)
    meas = ap.measure_loudness(silent_in)
    assert meas.is_silent is True
    assert meas.within_tolerance(-14.0, 1.0) is False
    assert math.isfinite(meas.input_i)
    assert math.isfinite(meas.input_tp)
    assert math.isfinite(meas.input_lra)
    assert math.isfinite(meas.input_thresh)
    assert math.isfinite(meas.target_offset)

    silent_out = tmp_path / "silence_norm.wav"
    res = ap.normalize_loudness(silent_in, silent_out)
    assert res.passed is False
    assert res.before.is_silent is True
    assert res.after.is_silent is True
    assert silent_out.is_file()

    verify_path = tmp_path / "verify_silent.json"
    merged = ap.update_verify_json(verify_path, res)
    assert merged["loudnorm"]["is_silent"] is True
    assert merged["loudnorm"]["within_tolerance"] is False


def test_scrubbed_env_and_denoise_fft_attenuates_noise_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ap = _ap()
    monkeypatch.setenv("DUMMY_SECRET_CANARY", "top-secret-123")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-canary")
    monkeypatch.delenv("VS_RNNOISE_MODEL", raising=False)

    env = ap._scrubbed_env()
    assert "DUMMY_SECRET_CANARY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert set(env).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})
    assert env.get("PATH")

    noisy_in = _write_noisy_speech_wav(tmp_path / "noisy.wav", duration_s=4.4)
    denoised_out = tmp_path / "denoised_fft.wav"
    res = ap.denoise_audio(
        noisy_in,
        denoised_out,
        config=ap.DenoiseConfig(backend="fft", noise_floor_db=-24.0),
    )
    assert res.backend_used == "fft"
    assert res.process_isolated is True
    assert res.output_path == denoised_out
    assert abs(res.duration_ms - 4400) <= 100

    noise_before_db = _rms_dbfs_window(noisy_in, 0.15, 0.90)
    noise_after_db = _rms_dbfs_window(denoised_out, 0.15, 0.90)
    speech_after_db = _rms_dbfs_window(denoised_out, 1.15, 2.05)

    assert noise_after_db < noise_before_db - 4.0
    assert speech_after_db > -26.0
    assert speech_after_db - noise_after_db > 10.0

    nlmeans_out = tmp_path / "denoised_nlmeans.wav"
    res_nlm = ap.denoise_audio(
        noisy_in,
        nlmeans_out,
        config=ap.DenoiseConfig(backend="nlmeans"),
    )
    assert res_nlm.backend_used == "nlmeans"
    assert nlmeans_out.is_file()


def test_denoise_rnnoise_missing_or_unsafe_model_raises_audio_polish_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ap = _ap()
    monkeypatch.delenv("VS_RNNOISE_MODEL", raising=False)
    src = _write_speech_like_wav(tmp_path / "voice.wav", duration_s=4.0)
    dst = tmp_path / "out.wav"

    with pytest.raises(ap.AudioPolishError):
        ap.denoise_audio(src, dst, config=ap.DenoiseConfig(backend="rnnoise", rnnoise_model_path=None))

    with pytest.raises(ap.AudioPolishError):
        ap.denoise_audio(
            src,
            dst,
            config=ap.DenoiseConfig(backend="rnnoise", rnnoise_model_path=tmp_path / "missing.rnnn"),
        )

    bad_dir = tmp_path / "dir_not_file.rnnn"
    bad_dir.mkdir()
    with pytest.raises(ap.AudioPolishError):
        ap.denoise_audio(src, dst, config=ap.DenoiseConfig(backend="rnnoise", rnnoise_model_path=bad_dir))

    unsafe_model = tmp_path / "bad;anullsrc.rnnn"
    unsafe_model.write_bytes(b"not-a-real-model")
    with pytest.raises(ap.AudioPolishError):
        ap.denoise_audio(src, dst, config=ap.DenoiseConfig(backend="rnnoise", rnnoise_model_path=unsafe_model))

    with pytest.raises(ValueError):
        ap.DenoiseConfig(noise_floor_db=-5.0)
    with pytest.raises(ValueError):
        ap.DenoiseConfig(mix=0.0)
    with pytest.raises(ValueError):
        ap.DenoiseConfig(highpass_hz=10)


def test_denoise_deepfilternet_process_isolated_and_unavailable_negative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ap = _ap()
    src = _write_speech_like_wav(tmp_path / "voice_df.wav", duration_s=4.0)
    dst = tmp_path / "voice_df_out.wav"

    # Negative: neither deepFilter binary nor `df` module installed -> clear AudioPolishError
    with monkeypatch.context() as mp:
        mp.setattr(ap.shutil, "which", lambda name, path=None: None if name == "deepFilter" else shutil.which(name))
        mp.setattr(
            ap.importlib.util,
            "find_spec",
            lambda name: None if name == "df" else importlib.util.find_spec(name),
        )
        with pytest.raises(ap.AudioPolishError, match="deepfilternet"):
            ap.denoise_audio(src, dst, config=ap.DenoiseConfig(backend="deepfilternet"))

    # Positive: stub `deepFilter` binary on PATH; verify process isolation scrubs host secrets!
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    leaked_env_marker = tmp_path / "child_env.txt"
    stub_df = bin_dir / "deepFilter"
    stub_df.write_text(
        f"""#!/bin/sh
env > "{leaked_env_marker}"
in_wav="$1"
out_dir="$3"
cp "$in_wav" "$out_dir/enhanced.wav"
""",
        encoding="utf-8",
    )
    stub_df.chmod(stub_df.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv("VS_SIGNING_SECRET", "must-never-leak-to-deepfilter")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.delenv("VS_RNNOISE_MODEL", raising=False)

    res = ap.denoise_audio(src, dst, config=ap.DenoiseConfig(backend="deepfilternet"))
    assert res.backend_used == "deepfilternet"
    assert res.license == "MIT OR Apache-2.0"
    assert res.process_isolated is True
    assert dst.is_file()
    assert abs(res.duration_ms - 4000) <= 150
    child_keys = {
        line.partition("=")[0] for line in leaked_env_marker.read_text(encoding="utf-8").splitlines() if "=" in line
    }
    assert "VS_SIGNING_SECRET" not in child_keys


def test_audio_polish_capabilities_reports_licenses_and_defaults() -> None:
    ap = _ap()
    caps = ap.audio_polish_capabilities()
    assert caps["ffmpeg"] is True
    assert caps["ffprobe"] is True
    assert caps["loudnorm"]["default_target_lufs"] == -14.0
    assert caps["loudnorm"]["default_tolerance_lu"] == 1.0
    backends = caps["denoise_backends"]
    assert backends["rnnoise"]["license"] == "BSD-3-Clause"
    assert backends["rnnoise"]["process_isolated"] is True
    assert backends["deepfilternet"]["license"] == "MIT OR Apache-2.0"
    assert backends["deepfilternet"]["process_isolated"] is True
    assert backends["fft"]["available"] is True


def test_render_waveform_video_1080x1920_solid_bg_ffprobe_loudnorm_and_pixels(tmp_path: Path) -> None:
    ap = _ap()
    audio_in = _write_speech_like_wav(tmp_path / "narration.wav", duration_s=4.5, peak_amplitude=0.07)
    out_mp4 = tmp_path / "waveform_solid.mp4"
    verify_json = tmp_path / "verify.json"

    wf_cfg = ap.WaveformOverlayConfig(
        width=960,
        height=220,
        mode="cline",
        color_hex="#38BDF8",
        opacity=0.90,
        position="bottom",
        margin_y=260,
        fps=30,
    )
    report = ap.render_waveform_video(
        audio_in,
        out_mp4,
        background_hex="#0B1020",
        video_width=1080,
        video_height=1920,
        waveform=wf_cfg,
        normalize=True,
        denoise=ap.DenoiseConfig(backend="fft"),
        verify_json_path=verify_json,
    )

    assert report.output_mp4 == out_mp4
    assert report.width == 1080
    assert report.height == 1920
    assert report.fps == 30
    assert report.video_codec == "h264"
    assert report.audio_codec == "aac"
    assert report.waveform_enabled is True
    assert abs(report.output_duration_ms - report.input_duration_ms) <= 150
    assert report.loudness is not None
    assert report.loudness.passed is True
    assert -15.0 <= report.loudness.after.input_i <= -13.0
    assert report.denoise is not None
    assert report.denoise.backend_used == "fft"
    assert report.verify_json_path == verify_json

    probe = _ffprobe_json(out_mp4)
    streams = {s["codec_type"]: s for s in probe["streams"]}
    v_stream = streams["video"]
    a_stream = streams["audio"]
    assert v_stream["codec_name"] == "h264"
    assert v_stream["width"] == 1080
    assert v_stream["height"] == 1920
    assert v_stream["pix_fmt"] == "yuv420p"
    assert a_stream["codec_name"] == "aac"
    assert int(a_stream["sample_rate"]) == 48000

    verify_data = json.loads(verify_json.read_text(encoding="utf-8"))
    assert verify_data["loudnorm"]["within_tolerance"] is True
    assert -15.0 <= verify_data["loudnorm"]["measured_output_i_lufs"] <= -13.0

    # Extract mid-clip frame and verify bright cyan (#38BDF8) waveform pixels over #0B1020 background.
    frame_png = tmp_path / "frame_mid.png"
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-y",
            "-ss",
            "2.20",
            "-i",
            str(out_mp4),
            "-frames:v",
            "1",
            str(frame_png),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with Image.open(frame_png) as img:
        rgb = img.convert("RGB")
        assert rgb.size == (1080, 1920)
        bg_px = rgb.getpixel((540, 200))
        assert bg_px[0] < 35 and bg_px[1] < 40 and bg_px[2] < 65

        # Bottom waveform band: x in [60, 1020), y in [1440, 1660)
        wf_raw = rgb.crop((60, 1440, 1020, 1660)).tobytes()
        cyan_count = sum(
            1
            for i in range(0, len(wf_raw), 3)
            if wf_raw[i + 2] > 140 and wf_raw[i + 1] > 100 and (wf_raw[i + 2] - bg_px[2]) > 90
        )
        assert cyan_count >= 200, f"expected bright #38BDF8 waveform pixels, got {cyan_count}"


def test_render_waveform_video_optional_disabled_and_polish_final_mix(tmp_path: Path) -> None:
    ap = _ap()
    quiet_audio = _write_speech_like_wav(tmp_path / "quiet_no_wf.wav", duration_s=4.2, peak_amplitude=0.06)
    no_wf_mp4 = tmp_path / "no_waveform.mp4"
    report = ap.render_waveform_video(
        quiet_audio,
        no_wf_mp4,
        background_hex="#0B1020",
        waveform=None,
        fps=30,
        normalize=False,
    )
    assert report.waveform_enabled is False
    assert report.width == 1080 and report.height == 1920
    assert report.video_codec == "h264" and report.audio_codec == "aac"

    # Now polish the final mix in-place via polish_final_mix -> hits -14 LUFS +/- 1.0
    polished = ap.polish_final_mix(no_wf_mp4)
    assert polished.passed is True
    assert -15.0 <= polished.after.input_i <= -13.0

    # Calling polish_final_mix again when already in tolerance succeeds without failing
    second = ap.polish_final_mix(no_wf_mp4)
    assert second.passed is True
    assert second.before.input_i == second.after.input_i


def test_render_waveform_video_over_static_png_background(tmp_path: Path) -> None:
    ap = _ap()
    audio_in = _write_speech_like_wav(tmp_path / "voice_bg.wav", duration_s=4.2, peak_amplitude=0.30)
    bg_png = tmp_path / "poster.png"
    Image.new("RGB", (540, 960), (24, 32, 56)).save(bg_png, format="PNG")

    out_mp4 = tmp_path / "waveform_png_bg.mp4"
    report = ap.render_waveform_video(
        audio_in,
        out_mp4,
        background_video_or_image=bg_png,
        waveform=ap.WaveformOverlayConfig(position="center", mode="p2p"),
        normalize=True,
    )
    assert report.width == 1080
    assert report.height == 1920
    assert report.video_codec == "h264"
    assert report.audio_codec == "aac"
    assert abs(report.output_duration_ms - report.input_duration_ms) <= 150
    assert report.loudness is not None and report.loudness.passed is True


def test_filter_injection_and_missing_input_rejected_before_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ap = _ap()
    spawned: list[list[str]] = []

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        spawned.append(list(args[0]) if args else [])
        raise AssertionError("subprocess must not be spawned on invalid config")

    monkeypatch.setattr(subprocess, "Popen", _forbid_spawn)
    monkeypatch.setattr(subprocess, "run", _forbid_spawn)

    with pytest.raises(ValueError):
        ap.WaveformOverlayConfig(color_hex="#38BDF8;nullsrc")
    with pytest.raises(ValueError):
        ap.WaveformOverlayConfig(width=961)
    with pytest.raises(ValueError):
        ap.WaveformOverlayConfig(opacity=0.0)
    with pytest.raises(ValueError):
        ap.WaveformOverlayConfig(fps=17)
    with pytest.raises(ValueError):
        ap.WaveformOverlayConfig(margin_y=-5)

    valid_wav = _write_speech_like_wav(tmp_path / "ok.wav", duration_s=4.0)
    with pytest.raises(ValueError):
        ap.render_waveform_video(valid_wav, tmp_path / "bad.mp4", background_hex="#0B1020;nullsrc")
    with pytest.raises(ValueError):
        ap.render_waveform_video(valid_wav, tmp_path / "bad2.mp4", video_width=1081, video_height=1920)
    assert spawned == []

    missing = tmp_path / "does_not_exist.wav"
    with pytest.raises(ap.AudioPolishError):
        ap.measure_loudness(missing)
    with pytest.raises(ap.AudioPolishError):
        ap.normalize_loudness(missing, tmp_path / "out.wav")
    with pytest.raises(ap.AudioPolishError):
        ap.denoise_audio(missing, tmp_path / "out.wav")
    with pytest.raises(ap.AudioPolishError):
        ap.render_waveform_video(missing, tmp_path / "out.mp4")


def test_resolve_tenant_media_path_enforces_db_ownership_and_blocks_escapes(tmp_path: Path) -> None:
    ap = _ap()
    assert issubclass(ap.TenantMediaNotFoundError, LookupError)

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
    upload_a_ok_id = uuid.uuid4()
    upload_a_deleted_id = uuid.uuid4()
    upload_b_id = uuid.uuid4()

    storage_root = tmp_path / "storage"
    file_a = storage_root / str(tenant_a_id) / "jobs" / str(job_a_id) / "narration.wav"
    file_b = storage_root / str(tenant_b_id) / "jobs" / str(job_b_id) / "secret.wav"
    file_a.parent.mkdir(parents=True, exist_ok=True)
    file_b.parent.mkdir(parents=True, exist_ok=True)
    file_a.write_bytes(b"RIFF")
    file_b.write_bytes(b"RIFF")

    symlink_escape = storage_root / str(tenant_a_id) / "jobs" / "escape_link.wav"
    symlink_escape.symlink_to(file_b)

    with Session(engine) as session:
        session.add_all(
            [
                Tenant(id=tenant_a_id, name="Tenant A", plan="pro"),
                Tenant(id=tenant_b_id, name="Tenant B", plan="pro"),
                Job(id=job_a_id, tenant_id=tenant_a_id, topic="Topic A"),
                Job(id=job_b_id, tenant_id=tenant_b_id, topic="Topic B"),
                Upload(
                    id=upload_a_ok_id,
                    tenant_id=tenant_a_id,
                    filename="voice.wav",
                    size_bytes=1024,
                    status=UploadStatus.READY,
                ),
                Upload(
                    id=upload_a_deleted_id,
                    tenant_id=tenant_a_id,
                    filename="old.wav",
                    size_bytes=1024,
                    status=UploadStatus.DELETED,
                    deleted_at=datetime.now(UTC),
                ),
                Upload(
                    id=upload_b_id,
                    tenant_id=tenant_b_id,
                    filename="other.wav",
                    size_bytes=1024,
                    status=UploadStatus.READY,
                ),
            ]
        )
        session.commit()

        resolved = ap.resolve_tenant_media_path(
            storage_root,
            tenant_a_id,
            f"jobs/{job_a_id}/narration.wav",
            session=session,
            job_id=job_a_id,
            upload_id=upload_a_ok_id,
            must_exist=True,
        )
        assert resolved == file_a.resolve()

        # Cross-tenant job_id -> 404 TenantMediaNotFoundError
        with pytest.raises(ap.TenantMediaNotFoundError):
            ap.resolve_tenant_media_path(
                storage_root,
                tenant_a_id,
                f"jobs/{job_a_id}/narration.wav",
                session=session,
                job_id=job_b_id,
            )

        # Unknown job_id -> 404 TenantMediaNotFoundError
        with pytest.raises(ap.TenantMediaNotFoundError):
            ap.resolve_tenant_media_path(
                storage_root,
                tenant_a_id,
                f"jobs/{job_a_id}/narration.wav",
                session=session,
                job_id=uuid.uuid4(),
            )

        # Cross-tenant upload_id -> 404 TenantMediaNotFoundError
        with pytest.raises(ap.TenantMediaNotFoundError):
            ap.resolve_tenant_media_path(
                storage_root,
                tenant_a_id,
                f"jobs/{job_a_id}/narration.wav",
                session=session,
                upload_id=upload_b_id,
            )

        # Soft-deleted upload_id -> 404 TenantMediaNotFoundError
        with pytest.raises(ap.TenantMediaNotFoundError):
            ap.resolve_tenant_media_path(
                storage_root,
                tenant_a_id,
                f"jobs/{job_a_id}/narration.wav",
                session=session,
                upload_id=upload_a_deleted_id,
            )

        # Path traversal ../, tenant root '.', NUL byte, absolute path, symlink escape, missing file
        for bad_rel in (
            f"../{tenant_b_id}/jobs/{job_b_id}/secret.wav",
            "../../outside.wav",
            ".",
            "",
            "jobs/bad\x00.wav",
            str(file_b),
            "jobs/escape_link.wav",
        ):
            with pytest.raises(ap.TenantMediaNotFoundError):
                ap.resolve_tenant_media_path(storage_root, tenant_a_id, bad_rel, session=session)

        with pytest.raises(ap.TenantMediaNotFoundError):
            ap.resolve_tenant_media_path(
                storage_root,
                tenant_a_id,
                "jobs/missing.wav",
                session=session,
                must_exist=True,
            )


def test_mp4_loudnorm_and_video_background_waveform_render(tmp_path: Path) -> None:
    ap = _ap()
    quiet_wav = _write_speech_like_wav(tmp_path / "quiet_src.wav", duration_s=4.3, peak_amplitude=0.06)
    unnorm_mp4 = tmp_path / "unnorm_bg.mp4"

    # First render with normalize=False to produce a valid MP4 background with quiet audio.
    rep_unnorm = ap.render_waveform_video(
        quiet_wav,
        unnorm_mp4,
        waveform=ap.WaveformOverlayConfig(position="top", mode="line"),
        normalize=False,
        verify_json_path=tmp_path / "verify_unnorm.json",
    )
    assert rep_unnorm.loudness is not None
    assert rep_unnorm.loudness.passed is False

    # Normalize the MP4 audio stream directly (-c:v copy -c:a aac) into a new MP4 and preserve container duration.
    before_probe = ap._probe_json(unnorm_mp4)
    before_video = next(s for s in before_probe["streams"] if s["codec_type"] == "video")
    norm_mp4 = tmp_path / "norm_direct.mp4"
    mp4_res = ap.normalize_loudness(unnorm_mp4, norm_mp4)
    assert mp4_res.passed is True
    assert -15.0 <= mp4_res.after.input_i <= -13.0
    after_probe = ap._probe_json(norm_mp4)
    after_video = next(s for s in after_probe["streams"] if s["codec_type"] == "video")
    assert int(after_video["nb_frames"]) == int(before_video["nb_frames"])
    assert abs(float(after_probe["format"]["duration"]) - float(before_video["duration"])) < 0.02

    # Render waveform overlay composited on top of the MP4 video background.
    over_video_mp4 = tmp_path / "over_video.mp4"
    rep_over_vid = ap.render_waveform_video(
        quiet_wav,
        over_video_mp4,
        background_video_or_image=unnorm_mp4,
        normalize=True,
    )
    assert rep_over_vid.width == 1080
    assert rep_over_vid.height == 1920
    assert abs(rep_over_vid.output_duration_ms - rep_over_vid.input_duration_ms) <= 150
    assert rep_over_vid.loudness is not None and rep_over_vid.loudness.passed is True


def test_live_subprocess_env_isolation_and_corrupt_verify_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ap = _ap()
    monkeypatch.setenv("DUMMY_SECRET_CANARY", "super-secret-value")
    env_exe = shutil.which("env")
    assert env_exe is not None
    proc = ap._run_media_cmd([env_exe], timeout_s=10)
    child_keys = {line.partition("=")[0] for line in proc.stdout.splitlines() if "=" in line}
    assert "DUMMY_SECRET_CANARY" not in child_keys

    corrupt_verify = tmp_path / "corrupt_verify.json"
    corrupt_verify.write_text('["not-an-object"]', encoding="utf-8")
    dummy_meas = ap.LoudnessMeasurement(-14.0, -1.8, 3.2, -24.0, 0.0, is_silent=False)
    dummy_res = ap.LoudnessResult(dummy_meas, dummy_meas, -14.0, 1.0, passed=True)
    with pytest.raises(ap.AudioPolishError):
        ap.update_verify_json(corrupt_verify, dummy_res)


@pytest.mark.parametrize(
    ("extension", "video_start", "video_duration", "audio_duration", "gap"),
    [
        pytest.param("mp4", 0.0, 6.6, 6.549, 0.0, id="partial-block"),
        pytest.param("mp4", 0.0, 6.6, 6.549, 0.051, id="real-and-false-gap"),
        pytest.param("mov", 0.0, 6.0, 5.6, 0.4, id="real-gap"),
        pytest.param("mp4", 0.8, 3.8, 4.6, 0.0, id="late-video"),
        pytest.param("mov", 0.0, 5.5, 6.5, 0.0, id="audio-overhang"),
    ],
)
def test_normalization_preserves_video_clock(
    tmp_path: Path, extension: str, video_start: float, video_duration: float, audio_duration: float, gap: float
) -> None:
    src = tmp_path / f"source.{extension}"
    dst = tmp_path / f"normalized.{extension}"
    # A short peak exercises dynamic loudnorm. The 2100 Hz cue follows the optional timestamp gap.
    signal = (
        r"0.08*sin(2*PI*440*t)+if(between(t\,0.2\,0.22)\,0.8*sin(2*PI*640*t)\,0)"
        r"+if(between(t\,4.0\,4.24)\,0.09*sin(2*PI*2100*t)\,0)"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-itsoffset",
            str(video_start),
            "-f",
            "lavfi",
            "-i",
            f"color=s=96x96:r=30:d={video_duration}",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={signal}:s=48000:d={audio_duration}",
            "-af",
            rf"asetpts=PTS+gte(T\,2)*{gap}/TB",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-b:a",
            "160k",
            str(src),
        ],
        check=True,
        timeout=30,
    )

    def frames(path: Path) -> list[dict[str, int]]:
        data = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "frame=pts,nb_samples",
                "-of",
                "json",
                str(path),
            ],
            timeout=30,
        )
        return json.loads(data)["frames"]

    def gaps(data: list[dict[str, int]]) -> list[int]:
        return [b["pts"] - a["pts"] - a["nb_samples"] for a, b in zip(data, data[1:], strict=False)]

    assert [n for n in gaps(frames(src)) if n] == ([round(gap * 48000)] if gap else [])
    assert _ap().normalize_loudness(src, dst).passed
    video = next(s for s in _ffprobe_json(dst)["streams"] if s["codec_type"] == "video")
    assert float(video["start_time"]) == pytest.approx(video_start, abs=0.001)
    assert float(video["duration"]) == pytest.approx(video_duration, abs=0.001)
    output = frames(dst)
    assert output[0]["pts"] == 0
    assert not any(gaps(output))
    end = (output[-1]["pts"] + output[-1]["nb_samples"]) / 48000
    assert end == pytest.approx(min(video_start + video_duration, audio_duration + gap), abs=1024 / 48000)

    # Duration and loudness can both pass when a cue moves. Locate it in 10 ms windows of decoded audio.
    pcm = subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(dst), "-vn", "-ac", "1", "-f", "f32le", "pipe:1"],
        timeout=30,
    )
    samples = np.frombuffer(pcm, dtype="<f4")
    windows = samples[: samples.size // 480 * 480].reshape(-1, 480)
    power = np.abs(np.fft.rfft(windows, axis=1)[:, 21])
    cue = np.flatnonzero(power > 0.4 * power.max())
    assert len(cue) >= 20
    assert cue[0] / 100 == pytest.approx(4.0 + gap, abs=0.011)


def test_video_endpoint_is_relative_to_container_start() -> None:
    endpoint = _ap()._video_stream_end_s_from_probe
    stream = {"codec_type": "video", "start_time": "5.8", "duration": "3.8"}
    probe = {"format": {"start_time": "5.0"}, "streams": [{"codec_type": "audio"}, stream]}
    assert endpoint(probe) == pytest.approx(4.6)
    stream["start_time"] = "5.0"
    assert endpoint(probe) == pytest.approx(3.8)
    stream["start_time"] = "N/A"
    assert endpoint(probe) == pytest.approx(3.8)
    stream["duration"] = "nan"
    assert endpoint(probe) is None
    assert endpoint({"streams": [{"codec_type": "audio"}]}) is None
