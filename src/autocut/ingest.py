from __future__ import annotations

import shutil
import time
from pathlib import Path

from .config import AppConfig
from .library import Recording, project_for_source

MEDIA_EXTS = {".mov", ".mp4", ".mkv"}


def find_new_sources(recording_root: Path, library_root: Path) -> list[Path]:
    """Return OBS files not yet imported (raw copy not present in library)."""
    new = []
    for f in sorted(recording_root.rglob("*")):
        if f.is_file() and f.suffix.lower() in MEDIA_EXTS:
            project_dir = project_for_source(library_root, f)
            if not (project_dir / "raw" / f.name).exists():
                new.append(f)
    return new


def ingest_one(source: Path, cfg: AppConfig) -> Path:
    lib = expand_library(cfg)
    rec = Recording.create(lib, source)
    dest = rec.raw_dir / source.name
    shutil.copy2(source, dest)
    return dest


def expand_library(cfg: AppConfig) -> Path:
    lib = Path(cfg.library_root).expanduser()
    lib.mkdir(parents=True, exist_ok=True)
    return lib


def watch(cfg: AppConfig, once: bool = True) -> None:
    root = Path(cfg.recording_root).expanduser()
    while True:
        for src in find_new_sources(root, expand_library(cfg)):
            print(f"ingest: {src.name} -> {ingest_one(src, cfg)}")
        if once:
            break
        time.sleep(5)
