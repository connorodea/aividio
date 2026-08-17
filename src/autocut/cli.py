from __future__ import annotations

import shutil
import sys
from pathlib import Path

import typer

from .config import load_config
from .ingest import find_new_sources, ingest_one, watch
from .library import Recording
from .pipeline import run_pipeline

app = typer.Typer(help="AutoCut: record a7II -> ingest -> AI edit.")


@app.command()
def ingest(once: bool = typer.Option(True, help="Copy all new recordings and exit")):
    """Copy new OBS recordings into the library."""
    cfg = load_config()
    if once:
        srcs = find_new_sources(
            Path(cfg.recording_root).expanduser(),
            Path(cfg.library_root).expanduser(),
        )
        for src in srcs:
            print(f"ingest: {src.name} -> {ingest_one(src, cfg)}")
    else:
        watch(cfg, once=False)


@app.command()
def new(source: Path):
    """Create a project directory for a recording."""
    cfg = load_config()
    rec = Recording.create(Path(cfg.library_root).expanduser(), source)
    print(rec.project_dir)


@app.command()
def edit(
    source: Path,
    script: str | None = typer.Option(None, help="Path to voiceover script text"),
    no_music: bool = typer.Option(False, "--no-music"),
    no_burn: bool = typer.Option(False, "--no-burn"),
):
    """Run the full AI edit pipeline on a recording."""
    cfg = load_config()
    rec = Recording.create(Path(cfg.library_root).expanduser(), source)
    vo = Path(script).read_text(encoding="utf-8") if script else None
    artifacts = run_pipeline(
        rec, cfg, voiceover_script=vo, skip_music=no_music, skip_burn=no_burn
    )
    for k, v in artifacts.items():
        print(f"{k}: {v}")


@app.command()
def record(
    seconds: float = typer.Option(0.0, help="Record for N seconds, then stop (0 = until Ctrl+C)"),
    profile: str = typer.Option("talking_head", help="sob profile"),
    sob_dir: str = typer.Option("~/SonyCameraCapture2026", help="sob tool working dir"),
    edit_after: bool = typer.Option(True, help="Auto-ingest + AI-edit when done"),
):
    """Start an OBS recording via sob, stop it, then ingest + edit."""
    import json
    import subprocess
    import time

    sob_root = Path(sob_dir).expanduser()
    cfg_file = sob_root / "config.yaml"

    subprocess.run(["sob", "start", "--profile", profile, "-c", str(cfg_file)], check=True, cwd=sob_root)
    print(f"recording... (profile={profile})")
    try:
        if seconds > 0:
            time.sleep(seconds)
            subprocess.run(["sob", "stop", "-c", str(cfg_file)], check=True, cwd=sob_root)
        else:
            input("press Enter to stop recording...")
            subprocess.run(["sob", "stop", "-c", str(cfg_file)], check=True, cwd=sob_root)
    finally:
        pass

    if not edit_after:
        return
    res = subprocess.run(
        ["sob", "recent", "-n", "1", "--json", "-c", str(cfg_file)],
        check=True, capture_output=True, text=True, cwd=sob_root,
    )
    recs = json.loads(res.stdout)
    if not recs:
        print("no new recording found")
        return
    newest = Path(recs[0]["path"] if isinstance(recs[0], dict) else recs[0])
    ingest()  # copies newest into library
    edit(newest)


@app.command()
def watch():
    """Watch the OBS recording root and ingest new files continuously."""
    cfg = load_config()
    watch(cfg, once=False)


@app.command()
def doctor():
    """Check all required tools and config."""
    cfg = load_config()
    checks = {
        "config": "ok",
        "ffmpeg": "ok" if _which("ffmpeg") else "MISSING",
        "whisper-cli": "ok" if Path(cfg.pipeline.whisper_cli).exists() else "MISSING",
        "model": "ok" if Path(cfg.pipeline.whisper_model).expanduser().exists() else "MISSING",
        "music_root": "ok" if Path(cfg.music_root).expanduser().exists() else "MISSING",
        "recording_root": "ok" if Path(cfg.recording_root).expanduser().exists() else "MISSING",
    }
    for k, v in checks.items():
        print(f"{k:16} {v}")
    if any(v != "ok" for v in checks.values()):
        sys.exit(1)


def _which(cmd: str) -> str | None:
    return shutil.which(cmd)


if __name__ == "__main__":
    app()
