from __future__ import annotations

import json
from pathlib import Path

from .utils import run


def probe(path: Path) -> dict:
    res = run([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ])
    return json.loads(res.stdout)


def contact_sheet(video: Path, out_dir: Path, n: int = 4) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "contact-sheet.jpg"
    dur = float(probe(video)["format"].get("duration", 0) or 0)
    # never request more frames than the video can provide
    if dur > 0:
        n = max(1, min(n, int(dur)))
    fps_expr = f"1/{n}:round=down" if n > 1 else "1"
    run([
        "ffmpeg", "-y", "-i", str(video),
        "-vf", f"fps={fps_expr},scale=480:-2,tile=1x{n}",
        "-frames:v", "1", str(out),
    ])
    return out


def write_manifest(rec, artifacts: dict[str, Path], cfg, extra: dict | None = None) -> Path:
    manifest = {
        "source": str(rec.source),
        "project": str(rec.project_dir),
        "artifacts": {k: str(v) for k, v in artifacts.items()},
        "config": cfg.model_dump() if hasattr(cfg, "model_dump") else {},
        "music_rights": "local_library_review",
        "voice": "openai_tts_generated",
        "status": "private_review_ready",
        **(extra or {}),
    }
    out = rec.out_dir / "manifest.json"
    out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return out


def build_opencut(rec, artifacts: dict[str, Path]) -> Path | None:
    """Create an editable OpenCut project from the picture master (reuse edit-video skill)."""
    script = Path("/Users/connorodea/.claude/skills/edit-video/scripts/build_opencut_project.py")
    master = artifacts.get("master")
    if not master:
        return None
    out = rec.out_dir / "opencut-project"
    import shutil
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    run([
        "python3", str(script), "--name", rec.project_dir.name,
        "--output-dir", str(out), "--picture", str(master),
    ])
    return out
