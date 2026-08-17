from __future__ import annotations

import json
from pathlib import Path

from ..config import AppConfig
from ..utils import run


def render_openshot(
    source: Path,
    segs: list[tuple[float, float]],
    cfg: AppConfig,
    out_dir: Path,
    voiceover: Path | None = None,
    music: Path | None = None,
) -> Path:
    """Render via libopenshot Timeline (Python 3.14 SWIG bindings)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "master.mp4"
    if out.exists():
        return out

    spec = {
        "source": str(source),
        "segments": [[round(s, 3), round(e, 3)] for s, e in segs],
        "voiceover": str(voiceover) if voiceover else None,
        "music": str(music) if music else None,
        "fps": 30,
        "width": 1920,
        "height": cfg.pipeline.target_height,
        "out": str(out),
        "osp_out": str(out_dir / "project.osp"),
    }
    spec_path = out_dir / "job.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    script = Path(cfg.pipeline.openshot_script).expanduser()
    run([cfg.pipeline.openshot_python, str(script), str(spec_path)])
    return out
