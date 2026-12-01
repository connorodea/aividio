"""Apply Claude Motion's second-based cue windows to a Studio visual track."""

import json
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

from video_studio.render import xfade_frames
from video_studio.timeline import CutFx, Timeline

from .checkpoint import read_input


def _seconds(sheet: dict, key: str) -> Decimal:
    node = sheet
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ValueError(f"Missing time cue {key!r}")
        node = node[part]
    if type(node) not in (int, float):
        raise ValueError(f"Time cue {key!r} must be a nonnegative number of seconds")
    seconds = Decimal(str(node))
    if not seconds.is_finite() or seconds < 0:
        raise ValueError(f"Time cue {key!r} must be a nonnegative number of seconds")
    return seconds


def apply_windows(timeline: Timeline, sheet: dict, windows: list[tuple[str, str, str]]) -> Timeline:
    """One cue window repeats at all cuts; otherwise the windows match the cuts in order."""
    visuals = timeline.visuals()
    boundaries = [clip.start_ms for clip in visuals[1:]]
    ends = [clip.start_ms + clip.duration_ms for clip in visuals]
    if not boundaries or visuals[0].start_ms != 0 or ends != [*boundaries, timeline.duration_ms]:
        raise ValueError("Supply consecutive scenes covering the full timeline, with at least one cut")
    if len(windows) not in (1, len(boundaries)):
        raise ValueError(f"Supply one --window for every cut or one to repeat across all {len(boundaries)} cuts")
    total = _seconds(sheet, "duration")
    cuts = []
    for boundary, (style, start_key, end_key) in zip(
        boundaries, windows * len(boundaries) if len(windows) == 1 else windows, strict=True
    ):
        start, end = _seconds(sheet, start_key), _seconds(sheet, end_key)
        if not start < end <= total:
            raise ValueError(f"Expected {start_key} before {end_key}, both within the cue sheet duration")
        if style not in ("motion-dissolve", "motion-iris"):
            raise ValueError("Choose motion-dissolve or motion-iris")
        duration = end - start
        if not Decimal("0.1") <= duration <= 2:
            raise ValueError(f"Cue window {start_key} to {end_key} must be 0.1 to 2 seconds long")
        cuts.append(CutFx(at_ms=boundary, name=style, duration_ms=round(duration * 1000)))
    fx = timeline.effects
    if fx and fx.transitions:
        fx = fx.model_copy(update={"transitions": []})
    result = timeline.model_copy(update={"cuts": cuts, "effects": fx})
    if 0 in xfade_frames(result, visuals):
        raise ValueError("A scene is too short for a visible transition at this frame rate")
    return result


def _run(args) -> int:
    try:
        timeline = Timeline.model_validate_json(args.timeline.read_bytes())
        result = apply_windows(timeline, read_input(args.cues), args.window)
        with tempfile.TemporaryDirectory(dir=args.output.parent) as staging:
            temporary = Path(staging) / "timeline.json"
            temporary.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
            os.link(temporary, args.output)
    except FileExistsError:
        print("production motion-cuts: choose a new output file", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"production motion-cuts: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"timeline": str(args.output), "transitions": len(result.cuts)}))
    return 0


def register(group) -> None:
    command = group.add_parser("motion-cuts", help="Apply Claude Motion cue windows between scenes")
    command.add_argument("timeline", type=Path, help="Existing Studio timeline JSON")
    command.add_argument("cues", type=Path, help="Claude Motion timing JSON in seconds")
    command.add_argument("output", type=Path, help="New Studio timeline JSON in the same asset workspace")
    command.add_argument("--window", metavar=("STYLE", "START_CUE", "END_CUE"), nargs=3, action="append", required=True)
    command.set_defaults(func=_run)
