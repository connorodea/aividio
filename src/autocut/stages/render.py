from __future__ import annotations

from pathlib import Path

from ..config import AppConfig
from ..utils import run


def render_master(captioned: Path, out_dir: Path, cfg: AppConfig) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "master.mp4"
    if out.exists():
        return out
    h = cfg.pipeline.target_height
    run([
        "ffmpeg", "-y", "-i", str(captioned),
        "-vf", f"scale=-2:{h}",
        "-c:v", "libx264", "-crf", "18", "-preset", "slow",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", str(out),
    ])
    return out


def render_vertical(master: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "master-9x16.mp4"
    if out.exists():
        return out
    run([
        "ffmpeg", "-y", "-i", str(master),
        "-filter_complex",
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[b];"
        "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fp];"
        "[b][fp]overlay=(W-w)/2:(H-h)/2[v]",
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-crf", "18", "-preset", "fast",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out),
    ])
    return out
