from __future__ import annotations

import random
from pathlib import Path

from ..config import AppConfig
from ..utils import run


def pick_track(music_root: Path, exclude: str | None = None) -> Path | None:
    files = sorted(
        p
        for p in music_root.rglob("*")
        if p.suffix.lower() in {".mp3", ".m4a", ".wav", ".flac"}
    )
    if not files:
        return None
    return random.choice([f for f in files if f.name != exclude] or files)


def add_music_bed(
    cut: Path,
    voice: Path | None,
    track: Path,
    cfg: AppConfig,
    out_dir: Path,
) -> Path:
    """Mix music under the (cut) audio, sidechain-ducked by voice if present."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "music.mp4"
    if out.exists():
        return out
    if voice is None:
        run([
            "ffmpeg", "-y",
            "-i", str(cut), "-i", str(track),
            "-filter_complex",
            "[1:a]volume=0.12[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=2[a]",
            "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(out),
        ])
        return out
    run([
        "ffmpeg", "-y",
        "-i", str(cut), "-i", str(track), "-i", str(voice),
        "-filter_complex",
        "[1:a]volume=0.9[m];"
        "[2:a]asplit=2[v1][v2];"
        "[m][v1]sidechaincompress=threshold=0.05:ratio=8:attack=20:release=400[m_duck];"
        "[v2]volume=1.0[vo];"
        "[0:a][m_duck][vo]amix=inputs=3:duration=first:normalize=0[a]",
        "-map", "0:v", "-map", "[a]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(out),
    ])
    return out
