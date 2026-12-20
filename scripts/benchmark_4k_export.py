#!/usr/bin/env python3
"""Repeatable 1080p / 1440p (2K) / 2160p (4K) render-time & memory benchmark (VS-08-013).

Runs real FFmpeg renders through `video_studio.render.render` (full timeline with visual + audio +
burned-in caption) and verifies every output with `ffprobe` via `video_studio.export_formats.probe_export`.
Records host platform, wall time, realtime multiplier, peak RSS, file size, and CAX21 projections.

Usage:
    uv run python scripts/benchmark_4k_export.py --duration-s 5 --preset vertical --json
    uv run python scripts/benchmark_4k_export.py --duration-s 5 --preset landscape --keep-dir ./var/bench-4k
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import resource
import shutil
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

from PIL import Image, ImageDraw

from video_studio.export_formats import probe_export, resolve_export_dimensions
from video_studio.render import render
from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip

# Measured production CAX21 (4 vCPU Ampere ARM64, 8 GB RAM, 3000m worker) baseline at 1080p:
# 4-7 minutes wall time per 60 s video (plan.json VS-08-013).
CAX21_1080P_MIN_S_PER_60S = 240.0
CAX21_1080P_MAX_S_PER_60S = 420.0


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _peak_child_rss_mb() -> float:
    raw = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    # macOS reports ru_maxrss in bytes; Linux reports KiB.
    if sys.platform == "darwin":
        return round(raw / (1024 * 1024), 1)
    return round(raw / 1024, 1)


def _make_source_assets(asset_dir: Path, duration_s: float) -> tuple[Path, Path]:
    asset_dir.mkdir(parents=True, exist_ok=True)
    img_path = asset_dir / "scene_00.png"
    img = Image.new("RGB", (3840, 2160), (18, 28, 48))
    draw = ImageDraw.Draw(img)
    for idx in range(0, 3840, 120):
        color = (24 + (idx // 30) % 120, 48 + (idx // 20) % 140, 96 + (idx // 40) % 120)
        draw.rectangle([idx, 0, idx + 60, 2160], fill=color)
    draw.ellipse([1120, 280, 2720, 1880], outline=(245, 210, 90), width=18)
    img.save(img_path, format="PNG")

    wav_path = asset_dir / "narration.wav"
    sr = 48000
    total = int(round(duration_s * sr))
    buf = bytearray(total * 2)
    for i in range(total):
        t = i / sr
        val = int(round(0.25 * math.sin(2.0 * math.pi * 440.0 * t) * 32767.0))
        struct.pack_into("<h", buf, i * 2, val)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))
    return img_path, wav_path


def run_benchmark(
    *,
    duration_s: float = 5.0,
    preset: str = "vertical",
    resolutions: tuple[str, ...] = ("1080p", "1440p", "2160p"),
    fps: int = 30,
    keep_dir: Path | None = None,
) -> dict[str, object]:
    """Run real timeline renders across requested resolutions and return structured metrics."""
    duration_ms = round(duration_s * 1000)
    tmp_ctx = None
    if keep_dir is not None:
        root = Path(keep_dir)
        root.mkdir(parents=True, exist_ok=True)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="vs-bench-4k-")
        root = Path(tmp_ctx.name)

    try:
        assets_dir = root / "assets"
        img_path, wav_path = _make_source_assets(assets_dir, duration_s)
        prov = Provenance(source="procedural-benchmark", license="CC0-1.0")
        assets = [
            Asset(id="img0", kind="image", path=img_path.name, sha256=_sha256(img_path), provenance=prov),
            Asset(id="aud0", kind="audio", path=wav_path.name, sha256=_sha256(wav_path), provenance=prov),
        ]

        rows: list[dict[str, object]] = []
        baseline_wall: float | None = None

        for tier in resolutions:
            width, height = resolve_export_dimensions(preset, tier)
            tl = Timeline(
                width=width,
                height=height,
                fps=fps,
                duration_ms=duration_ms,
                assets=assets,
                items=[
                    VisualClip(asset_id="img0", start_ms=0, duration_ms=duration_ms, motion="zoom_in"),
                    AudioClip(asset_id="aud0", start_ms=0, duration_ms=duration_ms),
                    Caption(
                        text=f"Video Studio {tier} ({width}x{height}) benchmark", start_ms=0, duration_ms=duration_ms
                    ),
                ],
            )
            work_dir = root / f"work_{preset}_{tier}"
            out_mp4 = root / f"output_{preset}_{tier}_{width}x{height}.mp4"
            t0 = time.perf_counter()
            render(tl, assets_dir, work_dir, out_mp4, timeout_s=600)
            wall_s = time.perf_counter() - t0
            if baseline_wall is None:
                baseline_wall = wall_s

            rep = probe_export(out_mp4)
            ratio = round(wall_s / baseline_wall, 2) if baseline_wall > 0 else 1.0
            rt_factor = round(wall_s / duration_s, 2)
            mb = round(rep.size_bytes / (1024 * 1024), 3)
            bitrate_mbps = round((rep.size_bytes * 8) / (duration_s * 1_000_000), 2)
            rows.append(
                {
                    "resolution": tier,
                    "preset": preset,
                    "width": rep.width,
                    "height": rep.height,
                    "fps": fps,
                    "r_frame_rate": rep.r_frame_rate,
                    "video_codec": rep.video_codec,
                    "pix_fmt": rep.pix_fmt,
                    "audio_codec": rep.audio_codec,
                    "duration_ms": rep.duration_ms,
                    "wall_s": round(wall_s, 3),
                    "realtime_factor": rt_factor,
                    "vs_baseline_ratio": ratio,
                    "per_60s_video_s": round(rt_factor * 60.0, 1),
                    "size_bytes": rep.size_bytes,
                    "size_mb": mb,
                    "bitrate_mbps": bitrate_mbps,
                    "peak_child_rss_mb": _peak_child_rss_mb(),
                    "output_path": str(out_mp4) if keep_dir is not None else out_mp4.name,
                    "cax21_projected_60s_min_range": [
                        round(CAX21_1080P_MIN_S_PER_60S * ratio / 60.0, 1),
                        round(CAX21_1080P_MAX_S_PER_60S * ratio / 60.0, 1),
                    ],
                    "cax21_projected_10m_min_range": [
                        round(CAX21_1080P_MIN_S_PER_60S * ratio * 10.0 / 60.0, 1),
                        round(CAX21_1080P_MAX_S_PER_60S * ratio * 10.0 / 60.0, 1),
                    ],
                    "cax21_projected_30m_min_range": [
                        round(CAX21_1080P_MIN_S_PER_60S * ratio * 30.0 / 60.0, 1),
                        round(CAX21_1080P_MAX_S_PER_60S * ratio * 30.0 / 60.0, 1),
                    ],
                }
            )
            if keep_dir is None:
                shutil.rmtree(work_dir, ignore_errors=True)

        return {
            "host": {
                "platform": platform.platform(),
                "machine": platform.machine(),
                "cpu_count": os.cpu_count(),
                "python": platform.python_version(),
            },
            "config": {
                "duration_s": duration_s,
                "preset": preset,
                "fps": fps,
                "resolutions": list(resolutions),
            },
            "results": rows,
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark 1080p / 1440p (2K) / 2160p (4K) renders.")
    parser.add_argument("--duration-s", type=float, default=5.0, help="Clip duration in seconds (default: 5.0).")
    parser.add_argument(
        "--preset",
        default="vertical",
        choices=("vertical", "portrait45", "square", "landscape"),
        help="Aspect ratio preset (default: vertical).",
    )
    parser.add_argument(
        "--resolutions",
        default="1080p,1440p,2160p",
        help="Comma-separated resolution tiers (default: 1080p,1440p,2160p).",
    )
    parser.add_argument("--fps", type=int, default=30, choices=(30, 60), help="Frame rate (default: 30).")
    parser.add_argument("--keep-dir", type=Path, default=None, help="Optional directory to retain rendered MP4s.")
    parser.add_argument("--json", action="store_true", help="Emit single JSON object to stdout.")
    args = parser.parse_args(argv)

    tiers = tuple(t.strip() for t in args.resolutions.split(",") if t.strip())
    report = run_benchmark(
        duration_s=args.duration_s,
        preset=args.preset,
        resolutions=tiers,
        fps=args.fps,
        keep_dir=args.keep_dir,
    )
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    host = report["host"]
    print(f"Host: {host['platform']} ({host['machine']}, {host['cpu_count']} CPUs)")
    print(
        f"{'Tier':<8} {'Dims':<11} {'Wall(s)':>8} {'RT(x)':>7} {'vs1080p':>8} "
        f"{'MB':>7} {'Mbps':>6} {'RSS(MB)':>8} {'CAX21 60s(m)':>13}"
    )
    for r in report["results"]:
        cax = r["cax21_projected_60s_min_range"]
        print(
            f"{r['resolution']:<8} {r['width']}x{r['height']:<6} {r['wall_s']:>8.2f} "
            f"{r['realtime_factor']:>7.2f} {r['vs_baseline_ratio']:>7.2f}x "
            f"{r['size_mb']:>7.2f} {r['bitrate_mbps']:>6.2f} {r['peak_child_rss_mb']:>8.1f} "
            f"{cax[0]:>5.1f}-{cax[1]:<5.1f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
