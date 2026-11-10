"""Finish a studio render: DaVinci Resolve when it is available, otherwise the ffmpeg video that is already rendered.

The studio render always makes ``output.mp4`` with ffmpeg first, so a job has a finished video whatever happens next.
When ``VS_RESOLVE`` is on, Resolve renders the same timeline (``edit.fcpxml``) to a staging file, which replaces
``output.mp4`` only after it succeeds. Any Resolve failure (not installed, not running, scripting refused, render
failed, timed out) leaves the ffmpeg video in place. The result says which finisher ran, so the job records it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from video_studio.config import Settings
from video_studio.resolve_finish import Preset, ResolveUnavailableError, finish_with_resolve

log = logging.getLogger(__name__)

FINISHER_FFMPEG = "ffmpeg"
FINISHER_RESOLVE = "resolve"


def finish_render(
    settings: Settings,
    job_dir: Path,
    timeline_file: Path,
    out_path: Path,
    *,
    check: Callable[[Path], dict[str, Any] | None] | None = None,
    preset: Preset | None = None,
) -> dict[str, Any]:
    """Make ``out_path`` the finished video if Resolve can, and say which finisher ran.

    ``check`` looks at the Resolve render before it replaces the ffmpeg video. It returns extra facts for the result
    (for example the measured duration) or raises when the file is not what was asked for; a raise falls back.

    Returns ``{"finisher": "resolve" | "ffmpeg", "finisher_reason": str | None, ...check facts}``. On ``"ffmpeg"`` the
    file at ``out_path`` is the ffmpeg render, untouched.

    ``preset`` is the frame size and format Resolve renders at; pass the size of the ffmpeg video so both match.
    """
    if not settings.resolve_enabled:
        return {"finisher": FINISHER_FFMPEG, "finisher_reason": "DaVinci Resolve is turned off"}

    staged = out_path.with_name(f"{out_path.stem}.resolve.mp4")
    reason: str
    try:
        if preset is None:
            finish_with_resolve(job_dir, timeline_file, staged)
        else:
            finish_with_resolve(job_dir, timeline_file, staged, preset=preset)
    except ResolveUnavailableError as exc:
        log.info("DaVinci Resolve is not available; finishing with ffmpeg: %s", exc)
        reason = "DaVinci Resolve is not available on this computer"
    except Exception as exc:  # any Resolve failure: the ffmpeg video is already a finished video
        log.warning("DaVinci Resolve could not finish the video; keeping the ffmpeg video: %s", exc, exc_info=True)
        reason = "DaVinci Resolve could not finish the video, so the ffmpeg video is kept"
    else:
        if not (staged.is_file() and staged.stat().st_size > 0):
            reason = "DaVinci Resolve made no video, so the ffmpeg video is kept"
        else:
            try:
                facts = check(staged) if check is not None else None
            except Exception as exc:
                log.warning("DaVinci Resolve output failed the check; keeping the ffmpeg video: %s", exc)
                reason = "DaVinci Resolve's video did not match the cut, so the ffmpeg video is kept"
            else:
                os.replace(staged, out_path)
                return {"finisher": FINISHER_RESOLVE, "finisher_reason": None, **(facts or {})}
    staged.unlink(missing_ok=True)
    return {"finisher": FINISHER_FFMPEG, "finisher_reason": reason}
