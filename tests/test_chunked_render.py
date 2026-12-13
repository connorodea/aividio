"""Deterministic parallel frame-range chunk rendering tests (Goal 5c / R7).

Covers:
- Pure integer frame partitioning (`plan_chunks`, `validate_chunk_options`)
- Creative `RenderRequest` optional `chunk_frames`/`concurrency` validation
- `POST /v1/creative/renders/benchmark` HTTP auth, validation, and response contract
- Real FFmpeg lossless `-c copy` chunk concat + single-pass audio mux (`verify_video_cadence` + `verify_audio_clock`)
- Celery `chord` execution path (eager mode)
- Real Chromium 1-chunk vs 4-chunk parity tests proving identical frame count, uniform CFR cadence,
  and pixel-identical decoded frames (`framemd5`) across every frame including chunk seams:
  - Multi-layer `CreativeSpec`
  - Scene using `Math.random()`, `window.__vsRandom()`, `Date.now()`, `performance.now()`, and CSS `@keyframes`
  - Transparent ProRes 4444 `.mov` overlay
  - 10s 30fps speedup benchmark (>=2x speedup on 4+ cores)
  - Playable 9:16 1080x1920 H.264+AAC MP4 with audio + captions verified via ffprobe
"""

from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from video_studio.api import app, current_tenant
from video_studio.creative_contracts import RenderRequest
from video_studio.graphics import chunked_render
from video_studio.graphics.audio_clock import verify_audio_clock
from video_studio.graphics.chunked_render import (
    DEFAULT_CHUNK_FRAMES,
    FrameChunk,
    benchmark_chunked_render,
    concat_chunks,
    default_benchmark_spec,
    frame_md5_hashes,
    mux_audio_single_pass,
    plan_chunks,
    render_scene_chunked,
    validate_chunk_options,
)
from video_studio.graphics.creative_spec import CreativeSpec, compile_scene
from video_studio.graphics.render import CAPTURE_JS, browser_status, deterministic_timescale
from video_studio.graphics.scene import SceneSpec
from video_studio.graphics.video_clock import verify_video_cadence

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
NODE = shutil.which("node")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")


def _write_tone_wav(path: Path, duration_s: float, *, freq_hz: float = 440.0, sample_rate: int = 44100) -> Path:
    total_samples = round(duration_s * sample_rate)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        frames = bytearray()
        for i in range(total_samples):
            sample = int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<hh", sample, sample))
        wav.writeframes(bytes(frames))
    return path


def _ffprobe_json(path: Path) -> dict:
    proc = subprocess.run(
        [
            FFPROBE,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


# --- Pure unit tests (no browser required) ---------------------------------------------------------------------


def test_plan_chunks_partitions_contiguously_with_integer_bounds():
    assert plan_chunks(300, 90) == (
        FrameChunk(index=0, start_frame=0, frame_count=90),
        FrameChunk(index=1, start_frame=90, frame_count=90),
        FrameChunk(index=2, start_frame=180, frame_count=90),
        FrameChunk(index=3, start_frame=270, frame_count=30),
    )
    assert plan_chunks(300, 75) == (
        FrameChunk(index=0, start_frame=0, frame_count=75),
        FrameChunk(index=1, start_frame=75, frame_count=75),
        FrameChunk(index=2, start_frame=150, frame_count=75),
        FrameChunk(index=3, start_frame=225, frame_count=75),
    )
    single = plan_chunks(1, 90)
    assert single == (FrameChunk(index=0, start_frame=0, frame_count=1),)
    assert single[0].end_frame == 1


@pytest.mark.parametrize(
    ("total_frames", "chunk_frames"),
    [(0, 90), (-1, 90), (7201, 90), (10, 0), (10, -5), (10, True), (True, 10), (10.0, 5)],
)
def test_plan_chunks_rejects_invalid_inputs(total_frames, chunk_frames):
    with pytest.raises(ValueError):
        plan_chunks(total_frames, chunk_frames)


def test_validate_chunk_options_defaults_and_bounds():
    chunk, conc = validate_chunk_options(None, None)
    assert chunk == DEFAULT_CHUNK_FRAMES
    assert 1 <= conc <= 4
    assert validate_chunk_options(45, 2) == (45, 2)
    for bad in ((0, 2), (7201, 2), (90, 0), (90, 17), (True, 2), (90, False)):
        with pytest.raises(ValueError):
            validate_chunk_options(*bad)


def test_creative_render_request_accepts_optional_chunk_settings_for_mp4_only():
    base = {
        "library_id": "demo",
        "reference": {"design_id": "card", "revision": 1, "sha256": "a" * 64},
        "format": "mp4",
    }
    default_req = RenderRequest.model_validate(base)
    assert default_req.chunk_frames is None and default_req.concurrency is None

    chunked_req = RenderRequest.model_validate(base | {"chunk_frames": 90, "concurrency": 4})
    assert chunked_req.chunk_frames == 90 and chunked_req.concurrency == 4

    for invalid in (
        base | {"format": "png", "chunk_frames": 90},
        base | {"format": "jpeg", "concurrency": 2},
        base | {"chunk_frames": 0},
        base | {"concurrency": 17},
        base | {"chunk_frames": True},
        base | {"concurrency": False},
    ):
        with pytest.raises(ValidationError):
            RenderRequest.model_validate(invalid)


def test_capture_mjs_rejects_invalid_integer_frame_params(tmp_path):
    if NODE is None:
        pytest.skip("node not on PATH")
    for bad_cfg in (
        {"startFrame": -1, "frameCount": 10},
        {"startFrame": 1.5, "frameCount": 10},
        {"startFrame": 0, "frameCount": 0},
        {"startFrame": 0, "frameCount": "10"},
    ):
        cfg_path = tmp_path / "bad.json"
        cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
        proc = subprocess.run([NODE, str(CAPTURE_JS), str(cfg_path)], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 2
        assert "invalid" in proc.stderr


@needs_ffmpeg
def test_lossless_concat_and_single_pass_audio_mux_preserve_frame_hashes_and_clocks(tmp_path):
    fps = 30
    timescale = deterministic_timescale(fps)
    total_frames = 60
    full_mp4 = tmp_path / "full.mp4"
    subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=320x180:r={fps}:d=2",
            "-frames:v",
            str(total_frames),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-qp",
            "18",
            "-g",
            "1",
            "-bf",
            "0",
            "-threads",
            "1",
            "-x264-params",
            "deterministic=1:no-mbtree=1:rc-lookahead=0:aq-mode=0",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            str(timescale),
            str(full_mp4),
        ],
        check=True,
        timeout=30,
    )
    chunk_paths = []
    for idx in range(4):
        chunk_file = tmp_path / f"chunk_{idx}.mp4"
        start_s = (idx * 15) / fps
        subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-y",
                "-ss",
                f"{start_s:.6f}",
                "-i",
                str(full_mp4),
                "-frames:v",
                "15",
                "-c",
                "copy",
                "-video_track_timescale",
                str(timescale),
                str(chunk_file),
            ],
            check=True,
            timeout=30,
        )
        verify_video_cadence(chunk_file, 15, fps, timeout_s=30)
        chunk_paths.append(chunk_file)

    stitched = tmp_path / "stitched.mp4"
    concat_elapsed = concat_chunks(chunk_paths, stitched, fps=fps, timeout_s=30)
    assert concat_elapsed >= 0
    verify_video_cadence(stitched, total_frames, fps, timeout_s=30)
    expected_hashes = frame_md5_hashes(full_mp4)
    assert len(expected_hashes) == total_frames
    assert frame_md5_hashes(stitched) == expected_hashes

    tone = _write_tone_wav(tmp_path / "tone.wav", 2.0)
    muxed = tmp_path / "muxed.mp4"
    mux_elapsed = mux_audio_single_pass(stitched, muxed, frames=total_frames, fps=fps, audio_path=tone, timeout_s=30)
    assert mux_elapsed >= 0
    verify_video_cadence(muxed, total_frames, fps, timeout_s=30)
    verify_audio_clock(muxed, total_frames, fps, timeout_s=30)
    # Single-pass -c:v copy must keep every decoded video frame pixel-identical.
    assert frame_md5_hashes(muxed) == expected_hashes


@needs_ffmpeg
def test_celery_chord_executor_orchestrates_chunks_in_eager_mode(tmp_path, monkeypatch):
    from video_studio.worker import celery_app

    fps = 12
    timescale = deterministic_timescale(fps)
    spec = SceneSpec(html="<p>celery</p>", width=64, height=64, fps=fps, duration_s=2.0)

    def fake_worker(spec_payload, chunk_index, start_frame, frame_count, out_str, timeout_s, timeline_bt709):
        del spec_payload, timeout_s, timeline_bt709
        subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=#102030:s=64x64:r={fps}:d={frame_count / fps:.6f}",
                "-frames:v",
                str(frame_count),
                "-c:v",
                "libx264",
                "-qp",
                "18",
                "-g",
                "1",
                "-bf",
                "0",
                "-pix_fmt",
                "yuv420p",
                "-video_track_timescale",
                str(timescale),
                out_str,
            ],
            check=True,
            timeout=30,
        )
        return {
            "index": chunk_index,
            "start_frame": start_frame,
            "frame_count": frame_count,
            "path": out_str,
            "elapsed_s": 0.05,
        }

    monkeypatch.setattr(chunked_render, "browser_status", lambda: (True, ""))
    monkeypatch.setattr(chunked_render, "_render_chunk_worker", fake_worker)
    prev_eager = celery_app.conf.task_always_eager
    prev_prop = celery_app.conf.task_eager_propagates
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    try:
        out = tmp_path / "celery_out.mp4"
        result = render_scene_chunked(spec, out, chunk_frames=6, concurrency=4, executor="celery")
    finally:
        celery_app.conf.task_always_eager = prev_eager
        celery_app.conf.task_eager_propagates = prev_prop

    assert result.executor == "celery"
    assert result.frames == 24
    assert len(result.chunks) == 4
    verify_video_cadence(out, 24, fps, timeout_s=30)


def test_benchmark_http_endpoint_auth_validation_and_response(monkeypatch):
    fake_report = {
        "width": 320,
        "height": 180,
        "fps": 30,
        "frames": 60,
        "duration_s": 2.0,
        "chunk_frames": 15,
        "chunk_count": 4,
        "concurrency": 4,
        "serial_elapsed_s": 4.0,
        "parallel_elapsed_s": 1.5,
        "concat_elapsed_s": 0.02,
        "speedup": 2.667,
        "frame_count_match": True,
        "frame_hashes_identical": True,
        "seam_frames": [15, 30, 45],
        "seam_hashes_identical": True,
    }
    monkeypatch.setattr(chunked_render, "benchmark_chunked_render", lambda *a, **kw: fake_report)

    client = TestClient(app)
    # Without auth -> 401
    unauth = client.post("/v1/creative/renders/benchmark", json={"width": 320, "height": 180})
    assert unauth.status_code == 401

    import uuid

    app.dependency_overrides[current_tenant] = lambda: uuid.UUID("00000000-0000-4000-8000-000000000001")
    try:
        # Invalid odd width -> 422
        bad = client.post("/v1/creative/renders/benchmark", json={"width": 321, "height": 180})
        assert bad.status_code == 422

        # Unknown extra field -> 422
        extra = client.post("/v1/creative/renders/benchmark", json={"width": 320, "height": 180, "bogus": 1})
        assert extra.status_code == 422

        # Valid request -> 200
        ok = client.post(
            "/v1/creative/renders/benchmark",
            json={"width": 320, "height": 180, "fps": 30, "duration_s": 2.0, "chunk_frames": 15, "concurrency": 4},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json() == fake_report
    finally:
        app.dependency_overrides.pop(current_tenant, None)


# --- Real Chromium browser-backed parity & speedup tests -------------------------------------------------------


def _require_chromium() -> None:
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")


@pytest.mark.render
@needs_ffmpeg
def test_creative_spec_1_chunk_vs_4_chunk_pixel_identical_across_seams(tmp_path):
    _require_chromium()
    creative = CreativeSpec.model_validate(
        {
            "width": 320,
            "height": 240,
            "fps": 30,
            "frame_count": 60,
            "background": "#0B1020",
            "layers": [
                {
                    "kind": "rectangle",
                    "id": "bar",
                    "width": 48,
                    "height": 32,
                    "color": "#4CC9F0",
                    "start_frame": 0,
                    "end_frame": 60,
                    "keyframes": [
                        {"frame": 0, "x": 8, "y": 40, "opacity": 0.4, "easing": "ease_in_out"},
                        {"frame": 29, "x": 140, "y": 110, "rotation": 45, "opacity": 1.0, "easing": "ease_out"},
                        {"frame": 59, "x": 260, "y": 180, "rotation": 90, "opacity": 0.9},
                    ],
                },
                {
                    "kind": "text",
                    "id": "headline",
                    "width": 280,
                    "height": 64,
                    "color": "#FFD166",
                    "font_size": 24,
                    "font_id": "dejavu-sans-bold-v1",
                    "text": "Seam Parity Test",
                    "start_frame": 10,
                    "end_frame": 55,
                    "keyframes": [
                        {"frame": 0, "x": 16, "y": 12, "opacity": 0.2},
                        {"frame": 44, "x": 24, "y": 12, "opacity": 1.0},
                    ],
                },
            ],
        }
    )
    scene = compile_scene(creative)
    out_1 = tmp_path / "one_chunk.mp4"
    out_4 = tmp_path / "four_chunk.mp4"

    r1 = render_scene_chunked(scene, out_1, chunk_frames=60, concurrency=1, timeout_s=120)
    r4 = render_scene_chunked(scene, out_4, chunk_frames=15, concurrency=4, executor="process", timeout_s=120)

    assert r1.frames == r4.frames == 60
    assert len(r1.chunks) == 1 and len(r4.chunks) == 4
    verify_video_cadence(out_1, 60, 30, timeout_s=30)
    verify_video_cadence(out_4, 60, 30, timeout_s=30)

    hashes_1 = frame_md5_hashes(out_1)
    hashes_4 = frame_md5_hashes(out_4)
    assert len(hashes_1) == len(hashes_4) == 60
    assert hashes_1[0] != hashes_1[-1], "composition did not animate"
    assert hashes_1 == hashes_4, "1-chunk and 4-chunk outputs diverged on at least one frame"
    for seam in (15, 30, 45):
        assert hashes_1[seam - 1] == hashes_4[seam - 1]
        assert hashes_1[seam] == hashes_4[seam]


@pytest.mark.render
@needs_ffmpeg
def test_prng_virtual_date_and_css_keyframes_match_across_chunks(tmp_path):
    """Stop-condition guard: Math.random(), __vsRandom(), Date.now(), performance.now(), and CSS @keyframes
    must produce identical pixels across 1-chunk and 4-chunk boundaries."""
    _require_chromium()
    html = """<!doctype html><html><head><style>
      html, body { margin: 0; width: 100%; height: 100%; background: #0b1020; color: #fff;
        font-family: monospace; overflow: hidden; }
      @keyframes slide { from { transform: translateX(0px); } to { transform: translateX(200px); } }
      #cssbox { width: 32px; height: 24px; background: #4cc9f0; animation: slide 2s linear forwards; }
      #randbox { width: 32px; height: 24px; background: #f72585; margin-top: 8px; }
      #clock { font-size: 14px; margin: 8px; }
    </style></head><body>
      <div id="cssbox"></div>
      <div id="randbox"></div>
      <div id="clock"></div>
      <script>
        const randbox = document.getElementById("randbox");
        const clock = document.getElementById("clock");
        window.__vsSeek = (t) => {
          const f = window.__vsCurrentFrame;
          const r1 = Math.random();
          const r2 = window.__vsRandom("spark-" + f);
          randbox.style.transform = `translateX(${Math.round(r1 * 180)}px) scaleY(${(0.5 + r2).toFixed(3)})`;
          clock.textContent = `${f}|${Math.round(performance.now())}|${Date.now()}`;
        };
      </script>
    </body></html>"""
    spec = SceneSpec(html=html, width=256, height=128, fps=20, duration_s=2.0)
    out_1 = tmp_path / "prng_1.mp4"
    out_4 = tmp_path / "prng_4.mp4"

    render_scene_chunked(spec, out_1, chunk_frames=40, concurrency=1, timeout_s=120)
    render_scene_chunked(spec, out_4, chunk_frames=10, concurrency=4, timeout_s=120)

    h1 = frame_md5_hashes(out_1)
    h4 = frame_md5_hashes(out_4)
    assert len(h1) == len(h4) == 40
    assert len(set(h1)) >= 35
    assert h1 == h4


@pytest.mark.render
@needs_ffmpeg
def test_transparent_prores_chunked_matches_serial_and_preserves_alpha(tmp_path):
    _require_chromium()
    html = """<!doctype html><html><head><style>
      html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; }
      #dot { width: 24px; height: 24px; background: #00e5ff; border-radius: 50%; }
    </style></head><body>
      <div id="dot"></div>
      <script>
        const dot = document.getElementById("dot");
        window.__vsSeek = (t) => {
          dot.style.transform = `translate(${Math.round(t * 60)}px, 32px)`;
        };
      </script>
    </body></html>"""
    spec = SceneSpec(html=html, width=128, height=128, fps=12, duration_s=2.0, transparent=True)
    out_1 = tmp_path / "alpha_1.mov"
    out_4 = tmp_path / "alpha_4.mov"

    render_scene_chunked(spec, out_1, chunk_frames=24, concurrency=1, timeout_s=120)
    render_scene_chunked(spec, out_4, chunk_frames=6, concurrency=4, timeout_s=120)

    assert frame_md5_hashes(out_1) == frame_md5_hashes(out_4)
    rgba = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(out_4), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    assert rgba[3] == 0, "corner pixel lost transparency after chunked ProRes concat"


@pytest.mark.render
@needs_ffmpeg
def test_10s_30fps_4chunk_speedup_and_parity():
    _require_chromium()
    spec = default_benchmark_spec(width=640, height=360, fps=30, duration_s=10.0)
    report = benchmark_chunked_render(spec, chunk_frames=75, concurrency=4, timeout_s=180, verify_hashes=True)

    assert report["frames"] == 300
    assert report["chunk_count"] == 4
    assert report["frame_count_match"] is True
    assert report["frame_hashes_identical"] is True
    assert report["seam_hashes_identical"] is True
    assert report["seam_frames"] == [75, 150, 225]
    cpus = os.cpu_count() or 1
    if cpus >= 4:
        oversubscribed = hasattr(os, "getloadavg") and os.getloadavg()[0] > cpus * 1.5
        if oversubscribed:
            assert report["parallel_elapsed_s"] < report["serial_elapsed_s"], (
                f"expected 4-chunk render faster than serial even under load ({report})"
            )
        else:
            assert report["speedup"] >= 2.0, f"expected >=2.0x speedup on 4+ cores, got {report['speedup']}x ({report})"


@pytest.mark.render
@needs_ffmpeg
def test_playable_9_16_mp4_with_audio_and_captions_verified_via_ffprobe(tmp_path):
    """Produce a real playable 9:16 1080x1920 H.264+AAC MP4 via parallel chunks + single-pass audio mux
    and verify resolution, codecs, audio clock, captions, and duration within 150 ms."""
    _require_chromium()
    creative = CreativeSpec.model_validate(
        {
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "frame_count": 120,
            "background": "#0B1020",
            "layers": [
                {
                    "kind": "rectangle",
                    "id": "accent_bar",
                    "width": 920,
                    "height": 20,
                    "color": "#4CC9F0",
                    "start_frame": 0,
                    "end_frame": 120,
                    "keyframes": [
                        {"frame": 0, "x": 80, "y": 420, "scale": 0.2, "easing": "ease_out"},
                        {"frame": 119, "x": 80, "y": 420, "scale": 1.0},
                    ],
                },
                {
                    "kind": "text",
                    "id": "title",
                    "width": 920,
                    "height": 220,
                    "color": "#FFFFFF",
                    "font_size": 72,
                    "font_id": "dejavu-sans-bold-v1",
                    "text": "PARALLEL CHUNK RENDER",
                    "start_frame": 0,
                    "end_frame": 120,
                    "keyframes": [
                        {"frame": 0, "x": 80, "y": 240, "opacity": 0.4, "easing": "ease_out"},
                        {"frame": 20, "x": 80, "y": 220, "opacity": 1.0},
                    ],
                },
                {
                    "kind": "rectangle",
                    "id": "caption_bg",
                    "width": 960,
                    "height": 180,
                    "color": "#162447",
                    "start_frame": 0,
                    "end_frame": 120,
                    "keyframes": [{"frame": 0, "x": 60, "y": 1480}],
                },
                {
                    "kind": "text",
                    "id": "caption_1",
                    "width": 900,
                    "height": 140,
                    "color": "#FFD166",
                    "font_size": 52,
                    "font_id": "dejavu-sans-bold-v1",
                    "text": "Frame-exact parallel chunks",
                    "start_frame": 0,
                    "end_frame": 60,
                    "keyframes": [{"frame": 0, "x": 90, "y": 1520}],
                },
                {
                    "kind": "text",
                    "id": "caption_2",
                    "width": 900,
                    "height": 140,
                    "color": "#FFD166",
                    "font_size": 52,
                    "font_id": "dejavu-sans-bold-v1",
                    "text": "Stitched losslessly with FFmpeg",
                    "start_frame": 60,
                    "end_frame": 120,
                    "keyframes": [{"frame": 0, "x": 90, "y": 1520}],
                },
            ],
        }
    )
    scene = compile_scene(creative)
    audio_wav = _write_tone_wav(tmp_path / "narration.wav", 4.0, freq_hz=523.25)
    out_mp4 = tmp_path / "evidence_9_16.mp4"

    result = render_scene_chunked(
        scene,
        out_mp4,
        chunk_frames=30,
        concurrency=4,
        audio_path=audio_wav,
        timeout_s=180,
    )
    assert result.frames == 120
    assert len(result.chunks) == 4
    assert out_mp4.is_file() and out_mp4.stat().st_size > 0

    info = _ffprobe_json(out_mp4)
    video_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
    audio_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(video_streams) == 1 and len(audio_streams) == 1
    v, a = video_streams[0], audio_streams[0]
    assert v["codec_name"] == "h264"
    assert (int(v["width"]), int(v["height"])) == (1080, 1920)
    assert v["pix_fmt"] == "yuv420p"
    assert int(v["nb_frames"]) == 120
    assert a["codec_name"] == "aac"
    assert int(a["sample_rate"]) == 44100
    assert int(a["channels"]) == 2
    duration_s = float(info["format"]["duration"])
    assert abs(duration_s - 4.0) <= 0.15

    verify_video_cadence(out_mp4, 120, 30, timeout_s=30)
    verify_audio_clock(out_mp4, 120, 30, timeout_s=30)

    # Confirm caption band renders visible gold pixels (#FFD166) in both caption halves (frame 15 and frame 75).
    for frame_idx in (15, 75):
        crop_rgb = subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-i",
                str(out_mp4),
                "-vf",
                f"select='eq(n,{frame_idx})',crop=900:140:90:1520",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
        gold_pixels = sum(
            1
            for offset in range(0, len(crop_rgb), 3)
            if crop_rgb[offset] > 200 and crop_rgb[offset + 1] > 160 and crop_rgb[offset + 2] < 130
        )
        assert gold_pixels > 500, f"caption text not visible on frame {frame_idx} (gold_pixels={gold_pixels})"
