"""Deterministic parallel frame-range chunk renderer for headless Chromium graphics.

Partitions a ``SceneSpec`` into contiguous integer frame-range chunks ``[start_frame, start_frame + frame_count)``,
renders up to ``concurrency`` chunks concurrently in isolated sandboxed Chromium + FFmpeg processes (via a local
``ProcessPoolExecutor`` or Celery ``chord``), validates every chunk's constant frame cadence with
``verify_video_cadence``, stitches chunks losslessly with ``ffmpeg -f concat -safe 0 -i chunks.txt -c copy``, and
optionally muxes canonical 44.1 kHz stereo AAC audio in a single pass with ``-c:v copy``.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import multiprocessing
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

from video_studio.graphics.audio_clock import AudioClockError, verify_audio_clock
from video_studio.graphics.render import (
    DEFAULT_TIMEOUT_S,
    MAX_TIMEOUT_S,
    STILL_FORMATS,
    GraphicsRenderError,
    browser_status,
    deterministic_timescale,
    render_scene,
)
from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, SceneSpec
from video_studio.graphics.video_clock import FrameClockError, verify_video_cadence

DEFAULT_CHUNK_FRAMES = 90
MIN_CHUNK_FRAMES = 1
MAX_CHUNK_FRAMES = int(MAX_DURATION_S * MAX_FPS)
MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 16
ExecutorKind = Literal["process", "thread", "celery"]


def default_concurrency() -> int:
    """Default bounded worker concurrency for local parallel chunk rendering."""
    return min(4, max(1, os.cpu_count() or 1))


@dataclass(frozen=True)
class FrameChunk:
    """One contiguous, zero-based integer frame range ``[start_frame, end_frame)``."""

    index: int
    start_frame: int
    frame_count: int

    @property
    def end_frame(self) -> int:
        return self.start_frame + self.frame_count


@dataclass(frozen=True)
class ChunkTiming:
    """Wall-clock timing for one completed chunk."""

    index: int
    start_frame: int
    frame_count: int
    elapsed_s: float


@dataclass(frozen=True)
class ChunkedRenderResult:
    """Verified result of a chunked (1-chunk or N-chunk) graphics render."""

    path: Path
    frames: int
    width: int
    height: int
    fps: int
    chunk_frames: int
    concurrency: int
    chunks: tuple[FrameChunk, ...]
    chunk_timings: tuple[ChunkTiming, ...]
    elapsed_s: float
    concat_elapsed_s: float
    mux_elapsed_s: float
    executor: ExecutorKind


def validate_chunk_options(chunk_frames: int | None, concurrency: int | None) -> tuple[int, int]:
    """Validate and resolve ``(chunk_frames, concurrency)`` with strict integer bounds."""
    resolved_chunk = DEFAULT_CHUNK_FRAMES if chunk_frames is None else chunk_frames
    resolved_concurrency = default_concurrency() if concurrency is None else concurrency
    if type(resolved_chunk) is not int or not MIN_CHUNK_FRAMES <= resolved_chunk <= MAX_CHUNK_FRAMES:
        raise ValueError(f"chunk_frames must be an integer in [{MIN_CHUNK_FRAMES}, {MAX_CHUNK_FRAMES}]")
    if type(resolved_concurrency) is not int or not MIN_CONCURRENCY <= resolved_concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"concurrency must be an integer in [{MIN_CONCURRENCY}, {MAX_CONCURRENCY}]")
    return resolved_chunk, resolved_concurrency


def plan_chunks(total_frames: int, chunk_frames: int = DEFAULT_CHUNK_FRAMES) -> tuple[FrameChunk, ...]:
    """Partition ``total_frames`` into contiguous, non-overlapping integer ``FrameChunk`` ranges."""
    if type(total_frames) is not int or not 1 <= total_frames <= MAX_CHUNK_FRAMES:
        raise ValueError(f"total_frames must be an integer in [1, {MAX_CHUNK_FRAMES}]")
    if type(chunk_frames) is not int or not MIN_CHUNK_FRAMES <= chunk_frames <= MAX_CHUNK_FRAMES:
        raise ValueError(f"chunk_frames must be an integer in [{MIN_CHUNK_FRAMES}, {MAX_CHUNK_FRAMES}]")
    chunks: list[FrameChunk] = []
    start = 0
    idx = 0
    while start < total_frames:
        count = min(chunk_frames, total_frames - start)
        chunks.append(FrameChunk(index=idx, start_frame=start, frame_count=count))
        start += count
        idx += 1
    return tuple(chunks)


def _render_chunk_worker(
    spec_payload: dict[str, Any],
    chunk_index: int,
    start_frame: int,
    frame_count: int,
    out_str: str,
    timeout_s: float,
    timeline_bt709: bool,
) -> dict[str, Any]:
    """Top-level picklable worker that renders and cadence-verifies one frame-range chunk."""
    t0 = time.monotonic()
    spec = SceneSpec.model_validate(spec_payload)
    out = Path(out_str)
    render_scene(
        spec,
        out,
        timeout_s=timeout_s,
        timeline_bt709=timeline_bt709,
        start_frame=start_frame,
        frame_count=frame_count,
        deterministic_chunks=True,
        skip_probe=True,
    )
    cadence_timeout = max(1, min(3600, int(math.ceil(timeout_s))))
    try:
        verify_video_cadence(out, frame_count, spec.fps, timeout_s=cadence_timeout)
    except FrameClockError as exc:
        raise GraphicsRenderError(f"chunk {chunk_index} failed frame cadence verification") from exc
    elapsed = time.monotonic() - t0
    return {
        "index": chunk_index,
        "start_frame": start_frame,
        "frame_count": frame_count,
        "path": str(out),
        "elapsed_s": elapsed,
    }


def _quote_concat_path(path: Path) -> str:
    """Escape a local filesystem path for FFmpeg's concat demuxer list file."""
    escaped = str(path.resolve()).replace("'", "'\\''")
    return f"file '{escaped}'"


def _verify_stitched_stream(path: Path, spec: SceneSpec, *, timeout_s: float) -> None:
    """Verify stitched container stream headers (codec, dimensions, pix_fmt, frame count, duration)."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise FrameClockError("ffprobe unavailable")
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-select_streams",
                "v:0",
                "-show_streams",
                "-show_entries",
                "stream=codec_name,width,height,pix_fmt,time_base,duration_ts,nb_frames",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=timeout_s,
        )
        (stream,) = json.loads(proc.stdout)["streams"]
        tick = Fraction(stream["time_base"])
        expected_codec = "prores" if spec.transparent else "h264"
        expected_pix = {"yuva444p10le", "yuva444p12le"} if spec.transparent else {"yuv420p"}
        if (
            stream["codec_name"] != expected_codec
            or (int(stream["width"]), int(stream["height"])) != (spec.width, spec.height)
            or stream["pix_fmt"] not in expected_pix
            or int(stream["nb_frames"]) != spec.frame_count
            or abs(int(stream["duration_ts"]) * tick - Fraction(spec.frame_count, spec.fps)) > tick
        ):
            raise ValueError("stitched video stream metadata mismatch")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise FrameClockError("invalid stitched scene video") from exc


def concat_chunks(
    chunk_paths: list[Path],
    out_path: Path,
    *,
    fps: int,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> float:
    """Losslessly concatenate ordered chunk files via ``ffmpeg -f concat -safe 0 -i chunks.txt -c copy``."""
    if not chunk_paths:
        raise ValueError("concat_chunks requires at least one chunk")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise GraphicsRenderError("ffmpeg is required for lossless chunk concat")
    t0 = time.monotonic()
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if len(chunk_paths) == 1:
        shutil.copyfile(chunk_paths[0], out)
        return time.monotonic() - t0
    with tempfile.TemporaryDirectory(prefix="vs-concat-", dir=out.parent) as tmp_dir:
        list_file = Path(tmp_dir) / "chunks.txt"
        list_file.write_text("\n".join(_quote_concat_path(p) for p in chunk_paths) + "\n", encoding="utf-8")
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            "-video_track_timescale",
            str(deterministic_timescale(fps)),
        ]
        if out.suffix == ".mp4":
            cmd += ["-movflags", "+faststart"]
        cmd.append(str(out))
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise GraphicsRenderError(f"chunk concat exceeded {timeout_s:g}s limit") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[-500:]
            raise GraphicsRenderError(f"ffmpeg concat exited {proc.returncode}: {detail}")
    return time.monotonic() - t0


def mux_audio_single_pass(
    video_path: Path,
    out_path: Path,
    *,
    frames: int,
    fps: int,
    audio_path: Path | None = None,
    audio_gain_db: float = 0.0,
    timeout_s: int = 120,
) -> float:
    """Mux canonical 44.1 kHz stereo AAC audio onto a stitched MP4 in a single pass (``-c:v copy``).

    When ``audio_path`` is omitted, generates silent stereo AAC of exact duration ``frames / fps``.
    Verifies both ``verify_video_cadence`` and ``verify_audio_clock`` before publishing ``out_path``.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise GraphicsRenderError("ffmpeg is required for audio muxing")
    out = Path(out_path)
    if out.suffix != ".mp4":
        raise ValueError("single-pass audio muxing requires .mp4 output")
    if type(frames) is not int or not 1 <= frames <= MAX_CHUNK_FRAMES:
        raise ValueError("frames out of range")
    if type(fps) is not int or not 1 <= fps <= MAX_FPS:
        raise ValueError("fps out of range")
    expected_samples = round(frames * 44100 / fps)
    t0 = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_raw = tempfile.mkstemp(prefix=f".{out.stem}.", suffix=".mux.mp4", dir=out.parent)
    os.close(fd)
    staging = Path(staging_raw)
    try:
        if audio_path is not None:
            gain_filter = f",volume={audio_gain_db:g}dB" if audio_gain_db != 0 else ""
            audio_inputs = ["-i", str(audio_path)]
            af = (
                f"aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
                f"{gain_filter},apad,atrim=end_sample={expected_samples},asetpts=PTS-STARTPTS"
            )
        else:
            audio_inputs = ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
            af = f"atrim=end_sample={expected_samples},asetpts=PTS-STARTPTS"
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_path),
            *audio_inputs,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-af",
            af,
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-video_track_timescale",
            str(deterministic_timescale(fps)),
            "-movflags",
            "+faststart",
            str(staging),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise GraphicsRenderError(f"audio mux exceeded {timeout_s}s limit") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[-500:]
            raise GraphicsRenderError(f"ffmpeg audio mux exited {proc.returncode}: {detail}")
        try:
            verify_video_cadence(staging, frames, fps, timeout_s=timeout_s)
        except FrameClockError as exc:
            raise GraphicsRenderError("muxed video failed frame cadence verification") from exc
        try:
            verify_audio_clock(staging, frames, fps, timeout_s=timeout_s)
        except AudioClockError as exc:
            raise GraphicsRenderError("muxed audio failed sample clock verification") from exc
        os.replace(staging, out)
    finally:
        staging.unlink(missing_ok=True)
    return time.monotonic() - t0


def _run_chunks_celery(
    spec_payload: dict[str, Any],
    chunks: tuple[FrameChunk, ...],
    chunk_paths: list[Path],
    *,
    timeout_s: float,
    timeline_bt709: bool,
) -> list[dict[str, Any]]:
    """Execute frame chunks through Celery's ``chord``/``group`` orchestration."""
    from celery import chord, group

    from video_studio.worker import celery_app

    task_name = "video_studio.graphics.render_chunk"
    collect_name = "video_studio.graphics.collect_chunks"
    chunk_task = celery_app.tasks.get(task_name)
    if chunk_task is None:

        @celery_app.task(name=task_name)
        def _celery_render_chunk(
            payload: dict[str, Any],
            chunk_index: int,
            start_frame: int,
            frame_count: int,
            out_str: str,
            chunk_timeout_s: float,
            bt709: bool,
        ) -> dict[str, Any]:
            return _render_chunk_worker(payload, chunk_index, start_frame, frame_count, out_str, chunk_timeout_s, bt709)

        chunk_task = _celery_render_chunk

    collect_task = celery_app.tasks.get(collect_name)
    if collect_task is None:

        @celery_app.task(name=collect_name)
        def _celery_collect_chunks(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return sorted(results, key=lambda item: item["index"])

        collect_task = _celery_collect_chunks

    header = group(
        chunk_task.s(
            spec_payload,
            chunk.index,
            chunk.start_frame,
            chunk.frame_count,
            str(chunk_paths[chunk.index]),
            timeout_s,
            timeline_bt709,
        )
        for chunk in chunks
    )
    async_result = chord(header)(collect_task.s())
    return list(async_result.get(timeout=timeout_s))


def render_scene_chunked(
    spec: SceneSpec,
    out_path: Path,
    *,
    chunk_frames: int = DEFAULT_CHUNK_FRAMES,
    concurrency: int | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    timeline_bt709: bool = False,
    audio_path: Path | None = None,
    audio_gain_db: float = 0.0,
    executor: ExecutorKind = "thread",
    on_chunk_done: Callable[[ChunkTiming, int], None] | None = None,
) -> ChunkedRenderResult:
    """Render ``spec`` across deterministic parallel frame-range chunks and stitch losslessly.

    - Preserves all Chromium sandboxing, CSP, network blackhole, and cadence/clock checks.
    - Guarantees identical decoded frames across 1-chunk and N-chunk partitions.
    - Publishes ``out_path`` atomically only after every chunk and the final stitched artifact
      pass verification.
    """
    out = Path(out_path)
    if out.suffix in STILL_FORMATS:
        raise ValueError("chunked rendering is for video outputs (.mp4 or transparent .mov), not stills")
    if spec.transparent and out.suffix != ".mov":
        raise ValueError("transparent video output must be .mov (ProRes 4444)")
    if not spec.transparent and out.suffix != ".mp4":
        raise ValueError("opaque video output must be .mp4 (H.264)")
    if audio_path is not None and spec.transparent:
        raise ValueError("audio muxing requires opaque .mp4 output")
    if not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must be in (0, {MAX_TIMEOUT_S:g}]")
    if executor not in ("process", "thread", "celery"):
        raise ValueError("executor must be one of 'process', 'thread', 'celery'")

    resolved_chunk_frames, resolved_concurrency = validate_chunk_options(chunk_frames, concurrency)
    ok, reason = browser_status()
    if not ok:
        raise GraphicsRenderError(f"Chromium unavailable: {reason}")
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None or shutil.which("node") is None:
        raise GraphicsRenderError("ffmpeg, ffprobe, and node are required")

    total_frames = spec.frame_count
    chunks = plan_chunks(total_frames, resolved_chunk_frames)
    effective_workers = min(resolved_concurrency, len(chunks))
    spec_payload = spec.model_dump(mode="json")

    t_start = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".vs-chunked-", dir=out.parent))
    try:
        chunk_paths = [work / f"chunk_{chunk.index:04d}{out.suffix}" for chunk in chunks]
        raw_results: list[dict[str, Any]] = []

        if effective_workers == 1 and executor != "celery":
            for chunk in chunks:
                res = _render_chunk_worker(
                    spec_payload,
                    chunk.index,
                    chunk.start_frame,
                    chunk.frame_count,
                    str(chunk_paths[chunk.index]),
                    timeout_s,
                    timeline_bt709,
                )
                raw_results.append(res)
                if on_chunk_done is not None:
                    on_chunk_done(
                        ChunkTiming(chunk.index, chunk.start_frame, chunk.frame_count, res["elapsed_s"]),
                        len(chunks),
                    )
        elif executor == "celery":
            raw_results = _run_chunks_celery(
                spec_payload, chunks, chunk_paths, timeout_s=timeout_s, timeline_bt709=timeline_bt709
            )
            if on_chunk_done is not None:
                for item in raw_results:
                    on_chunk_done(
                        ChunkTiming(item["index"], item["start_frame"], item["frame_count"], item["elapsed_s"]),
                        len(chunks),
                    )
        else:
            pool_cls: Any = (
                concurrent.futures.ThreadPoolExecutor
                if executor == "thread"
                else concurrent.futures.ProcessPoolExecutor
            )
            pool_kwargs: dict[str, Any] = {"max_workers": effective_workers}
            if executor == "process":
                pool_kwargs["mp_context"] = multiprocessing.get_context("spawn")
            with pool_cls(**pool_kwargs) as pool:
                future_map = {
                    pool.submit(
                        _render_chunk_worker,
                        spec_payload,
                        chunk.index,
                        chunk.start_frame,
                        chunk.frame_count,
                        str(chunk_paths[chunk.index]),
                        timeout_s,
                        timeline_bt709,
                    ): chunk
                    for chunk in chunks
                }
                for future in concurrent.futures.as_completed(future_map):
                    res = future.result()
                    raw_results.append(res)
                    if on_chunk_done is not None:
                        on_chunk_done(
                            ChunkTiming(res["index"], res["start_frame"], res["frame_count"], res["elapsed_s"]),
                            len(chunks),
                        )

        raw_results.sort(key=lambda item: item["index"])
        timings = tuple(
            ChunkTiming(
                index=item["index"],
                start_frame=item["start_frame"],
                frame_count=item["frame_count"],
                elapsed_s=item["elapsed_s"],
            )
            for item in raw_results
        )

        stitched = work / f"stitched{out.suffix}"
        concat_elapsed = concat_chunks(chunk_paths, stitched, fps=spec.fps, timeout_s=timeout_s)

        cadence_timeout = max(1, min(3600, int(math.ceil(timeout_s))))
        try:
            verify_video_cadence(stitched, total_frames, spec.fps, timeout_s=cadence_timeout)
            _verify_stitched_stream(stitched, spec, timeout_s=timeout_s)
        except FrameClockError as exc:
            raise GraphicsRenderError("stitched video failed frame cadence verification") from exc

        mux_elapsed = 0.0
        final_candidate = stitched
        if audio_path is not None:
            muxed = work / "muxed.mp4"
            mux_elapsed = mux_audio_single_pass(
                stitched,
                muxed,
                frames=total_frames,
                fps=spec.fps,
                audio_path=audio_path,
                audio_gain_db=audio_gain_db,
                timeout_s=cadence_timeout,
            )
            final_candidate = muxed

        os.replace(final_candidate, out)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return ChunkedRenderResult(
        path=out,
        frames=total_frames,
        width=spec.width,
        height=spec.height,
        fps=spec.fps,
        chunk_frames=resolved_chunk_frames,
        concurrency=effective_workers,
        chunks=chunks,
        chunk_timings=timings,
        elapsed_s=time.monotonic() - t_start,
        concat_elapsed_s=concat_elapsed,
        mux_elapsed_s=mux_elapsed,
        executor=executor,
    )


def frame_md5_hashes(path: Path, *, timeout_s: int = 120) -> list[str]:
    """Return one MD5 hash per decoded video frame using FFmpeg's ``framemd5`` muxer."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise GraphicsRenderError("ffmpeg is required for framemd5 verification")
    proc = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "-"],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout_s,
    )
    return [line.rsplit(",", 1)[-1].strip() for line in proc.stdout.splitlines() if line and not line.startswith("#")]


def default_benchmark_spec(
    *,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    duration_s: float = 10.0,
) -> SceneSpec:
    """Build a deterministic Canvas2D particle composition for 1-chunk vs N-chunk benchmarking."""
    total_frames = max(1, round(duration_s * fps))
    html = f"""<!doctype html><html><head><meta charset="utf-8"><style>
      html, body {{ margin: 0; width: 100%; height: 100%; overflow: hidden; background: #0b1020; }}
      canvas {{ display: block; width: 100vw; height: 100vh; }}
    </style></head><body><canvas id="c" width="{width}" height="{height}"></canvas><script>
      const canvas = document.getElementById("c");
      const ctx = canvas.getContext("2d");
      const W = {width}, H = {height}, N = {total_frames};
      const particles = Array.from({{ length: 1200 }}, (_, i) => ({{
        x: window.__vsRandom("px-" + i) * W,
        y: window.__vsRandom("py-" + i) * H,
        vx: (window.__vsRandom("vx-" + i) - 0.5) * 120,
        vy: (window.__vsRandom("vy-" + i) - 0.5) * 120,
        s: 2 + (i % 4),
        c: i % 3 === 0 ? "#4cc9f0" : (i % 3 === 1 ? "#ffd166" : "#f72585"),
      }}));
      window.__vsSeek = (t) => {{
        const f = window.__vsCurrentFrame;
        ctx.fillStyle = "#0b1020";
        ctx.fillRect(0, 0, W, H);
        let energy = 0;
        for (let i = 0; i < particles.length; i += 1) {{
          const p = particles[i];
          const dx = Math.sin(t * 2.1 + i * 0.03) * 24;
          const dy = Math.cos(t * 1.7 + i * 0.05) * 24;
          for (let k = 0; k < 25; k += 1) {{
            energy += Math.sin(t + i * 0.01 + k * 0.13) * Math.cos(t * 0.7 - k * 0.17);
          }}
          const x = ((p.x + p.vx * t + dx) % W + W) % W;
          const y = ((p.y + p.vy * t + dy) % H + H) % H;
          ctx.fillStyle = p.c;
          ctx.fillRect(x | 0, y | 0, p.s, p.s);
        }}
        const bars = 24;
        const bw = (W * 0.8) / bars;
        for (let b = 0; b < bars; b += 1) {{
          const amp = 0.25 + 0.75 * Math.abs(Math.sin(t * 3.2 + b * 0.45));
          const bh = H * 0.22 * amp;
          ctx.fillStyle = b % 2 === 0 ? "#4cc9f0" : "#ffd166";
          ctx.fillRect(W * 0.1 + b * bw + 2, H * 0.72 - bh, Math.max(2, bw - 4), bh);
        }}
        ctx.fillStyle = "#ffffff";
        ctx.font = `700 ${{Math.round(Math.min(W, H) * 0.07)}}px sans-serif`;
        ctx.textAlign = "center";
        ctx.fillText(`AIVIDIO FRAME ${{f}}/${{N}} ${{energy.toFixed(0)}}`, W / 2, H * 0.22);
      }};
    </script></body></html>"""
    return SceneSpec(
        html=html,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
    )


def benchmark_chunked_render(
    spec: SceneSpec | None = None,
    *,
    chunk_frames: int = DEFAULT_CHUNK_FRAMES,
    concurrency: int = 4,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    verify_hashes: bool = True,
) -> dict[str, Any]:
    """Compare serial 1-chunk vs parallel N-chunk rendering on the same ``SceneSpec``."""
    target_spec = default_benchmark_spec() if spec is None else spec
    resolved_chunk_frames, resolved_concurrency = validate_chunk_options(chunk_frames, concurrency)
    total_frames = target_spec.frame_count
    with tempfile.TemporaryDirectory(prefix="vs-chunk-bench-") as tmp_dir:
        root = Path(tmp_dir)
        ext = ".mov" if target_spec.transparent else ".mp4"
        serial_out = root / f"serial{ext}"
        parallel_out = root / f"parallel{ext}"

        serial = render_scene_chunked(
            target_spec,
            serial_out,
            chunk_frames=total_frames,
            concurrency=1,
            timeout_s=timeout_s,
        )
        parallel = render_scene_chunked(
            target_spec,
            parallel_out,
            chunk_frames=resolved_chunk_frames,
            concurrency=resolved_concurrency,
            timeout_s=timeout_s,
        )

        seam_frames = [chunk.start_frame for chunk in parallel.chunks[1:]]
        frame_count_match = serial.frames == parallel.frames == total_frames
        hashes_identical: bool | None = None
        seam_hashes_identical: bool | None = None
        if verify_hashes:
            serial_hashes = frame_md5_hashes(serial_out)
            parallel_hashes = frame_md5_hashes(parallel_out)
            frame_count_match = len(serial_hashes) == len(parallel_hashes) == total_frames
            hashes_identical = serial_hashes == parallel_hashes
            seam_hashes_identical = all(
                0 <= idx < len(serial_hashes)
                and idx < len(parallel_hashes)
                and serial_hashes[idx] == parallel_hashes[idx]
                and (idx == 0 or serial_hashes[idx - 1] == parallel_hashes[idx - 1])
                for idx in seam_frames
            )

        speedup = round(serial.elapsed_s / parallel.elapsed_s, 3) if parallel.elapsed_s > 0 else 0.0
        return {
            "width": target_spec.width,
            "height": target_spec.height,
            "fps": target_spec.fps,
            "frames": total_frames,
            "duration_s": round(total_frames / target_spec.fps, 3),
            "chunk_frames": resolved_chunk_frames,
            "chunk_count": len(parallel.chunks),
            "concurrency": parallel.concurrency,
            "serial_elapsed_s": round(serial.elapsed_s, 3),
            "parallel_elapsed_s": round(parallel.elapsed_s, 3),
            "concat_elapsed_s": round(parallel.concat_elapsed_s, 3),
            "speedup": speedup,
            "frame_count_match": frame_count_match,
            "frame_hashes_identical": hashes_identical,
            "seam_frames": seam_frames,
            "seam_hashes_identical": seam_hashes_identical,
        }
