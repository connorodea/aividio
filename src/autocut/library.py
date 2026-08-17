from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

STAGE_DIRS = ["transcript", "edl", "cut", "voiceover", "music", "captions"]


def sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")


def project_for_source(library_root: Path, source: Path) -> Path:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", source.name)
    day = m.group(1) if m else date.today().isoformat()
    stem = sanitize(source.stem)
    return library_root / f"{day}_{stem}"


@dataclass
class Recording:
    project_dir: Path
    raw_dir: Path
    work_dir: Path
    out_dir: Path
    source: Path

    @classmethod
    def create(cls, library_root: Path, source: Path) -> "Recording":
        project_dir = project_for_source(library_root, source)
        raw_dir = project_dir / "raw"
        work_dir = project_dir / "work"
        out_dir = project_dir / "out"
        for d in [raw_dir, out_dir, *(work_dir / s for s in STAGE_DIRS)]:
            d.mkdir(parents=True, exist_ok=True)
        return cls(project_dir, raw_dir, work_dir, out_dir, source)
