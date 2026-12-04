"""Wrap the external ``clipsmachine`` clip engine.

clipsmachine (github.com/connorodea/clipsmachine-cli) turns a source video — a
URL or a local file — into vertical, captioned short clips. aividio calls it as
its *source-first* clip path (clip an existing video), as opposed to the
generate-from-topic pipeline. The clip worker verifies the resulting media
before making the collection available for review and download.

clipsmachine is imported lazily so importing this module never requires it (nor
Whisper/ffmpeg) to be installed — only calling :func:`generate_clips` does.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field

logger = logging.getLogger("vidmation.services.clipsmachine")


class ClipsMachineError(RuntimeError):
    """clipsmachine is missing or failed to produce clips."""


@dataclass
class ClipRequest:
    source: str                     # YouTube/video URL or local file path
    out_dir: str = "clips_output"
    num_clips: int = 3
    min_duration: float = 20.0
    max_duration: float = 60.0
    model: str = "base"             # Whisper size: tiny|base|small|...
    reframe: str = "fit"            # "fit" (blurred fill) | "crop"
    captions: str = "simple"        # "simple" | "animated" | "none"


@dataclass
class ClipResult:
    source_id: str
    clip_files: list[str] = field(default_factory=list)
    out_dir: str = ""

    @property
    def count(self) -> int:
        return len(self.clip_files)


def _load_pipeline():
    """Import clipsmachine lazily, with a clear install hint on failure."""
    try:
        return importlib.import_module("clipsmachine.pipeline")
    except ImportError as exc:  # pragma: no cover - exercised via the error path
        raise ClipsMachineError(
            "clipsmachine is not installed. Install it with: "
            "pip install git+https://github.com/connorodea/clipsmachine-cli"
        ) from exc


def generate_clips(req: ClipRequest) -> ClipResult:
    """Run clipsmachine for ``req`` and return the produced clip file paths."""
    pipeline = _load_pipeline()

    options = pipeline.Options(
        num_clips=req.num_clips,
        min_duration=req.min_duration,
        max_duration=req.max_duration,
        model=req.model,
        picker="heuristic",
        reframe=req.reframe,
        captions=req.captions,
        output_root=req.out_dir,
    )

    logger.info("clipsmachine: clipping %s (%d clips, %s captions)",
                req.source, req.num_clips, req.captions)
    try:
        result = pipeline.run(req.source, options)
    except Exception as exc:  # clipsmachine raises MediaError/RuntimeError/etc.
        raise ClipsMachineError(f"clipsmachine failed: {exc}") from exc

    clip_files = list(getattr(result, "clip_files", []) or [])
    if not clip_files:
        raise ClipsMachineError("clipsmachine produced no clips")

    return ClipResult(
        source_id=getattr(result, "source_id", ""),
        clip_files=clip_files,
        out_dir=getattr(result, "out_dir", req.out_dir),
    )
