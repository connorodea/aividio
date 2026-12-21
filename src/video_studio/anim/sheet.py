"""Pose sheets and an idle loop for a rig, rendered by the existing headless renderer (VS-14-002).

Python decides every number (angles, offsets, which mouth), clamps it to the rig's limits and hands the result to
``rig_scene.js``, which only writes it onto the SVG. So a pose can be tested without a browser.

The poses use the part ids of the spike's biped rigs: ``body``, ``head``, ``arm_l``, ``forearm_l``, ``arm_r``,
``forearm_r``, ``leg_l``, ``leg_r``. ``_l`` and ``_r`` are the left and right of the picture. Angles are SVG degrees:
positive turns clockwise on screen. A pose may name a part a rig does not have; that part is left alone.

Build the spike's files:  ``python -m video_studio.anim.sheet --out <dir> [--update-manifests]``
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from video_studio.anim.rig import RIGS_DIR, RigManifest, check_rig, rig_ids, sha256_file
from video_studio.graphics.render import GraphicsRenderError, RenderResult, render_scene
from video_studio.graphics.scene import SceneSpec

SCENE_JS = Path(__file__).resolve().parent / "rig_scene.js"
BACKGROUND = "#f3efe6"
INK = "#2a2438"
_XML_PROLOG = re.compile(r"^\s*<\?xml[^>]*\?>\s*")
MouthShape = Literal["A", "B", "C", "D", "E", "F", "G", "H", "X"]


class Pose(BaseModel):
    """One still of a rig. Everything not named stays at rest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rotate: dict[str, float] = Field(default_factory=dict)
    translate: dict[str, tuple[float, float]] = Field(default_factory=dict)
    mouth: MouthShape = "X"
    eyes: Literal["open", "closed"] = "open"
    pupil_scale: float = Field(default=1.0, gt=0, le=3)
    root_offset: tuple[float, float] = (0.0, 0.0)
    root_scale: tuple[float, float] = (1.0, 1.0)


SHEET_POSES: tuple[tuple[str, Pose], ...] = (
    ("neutral", Pose()),
    ("talk (mouth D)", Pose(mouth="D", rotate={"head": 4, "arm_r": -30, "forearm_r": -75, "arm_l": 6})),
    ("blink", Pose(eyes="closed", rotate={"head": -4})),
    ("arm raised", Pose(mouth="C", rotate={"head": 5, "body": 2, "arm_l": 100, "forearm_l": 30, "arm_r": -8})),
    (
        "walk step",
        Pose(
            mouth="A",
            rotate={
                "body": 5,
                "head": -3,
                "leg_l": 20,
                "leg_r": -4,
                "arm_l": -8,
                "forearm_l": 15,
                "arm_r": -14,
                "forearm_r": -55,
            },
            translate={"leg_l": (0, -14)},
            root_offset=(0, -6),
        ),
    ),
    (
        "surprised",
        Pose(
            mouth="E",
            pupil_scale=0.6,
            rotate={"arm_l": 95, "forearm_l": 35, "arm_r": -95, "forearm_r": -35, "leg_l": 10, "leg_r": -10},
            root_offset=(0, -22),
            root_scale=(0.97, 1.04),
        ),
    ),
)

# A short spoken phrase as Rhubarb shapes, eight per second, then rest.
_IDLE_MOUTHS: tuple[MouthShape, ...] = ("X", "X", "X", "B", "C", "D", "C", "B", "A", "E", "F", "B", "D", "C", "B", "A")
_IDLE_BLINKS_S = ((1.10, 1.24), (2.55, 2.67))
_BOB_PERIOD_S = 1.5


def clamp_pose(manifest: RigManifest, pose: Pose) -> Pose:
    """The pose with each rotation held inside its part's ``rotate_deg`` and parts the rig lacks removed."""
    limits = {p.id: p.rotate_deg for p in manifest.parts}
    rotate = {pid: min(max(deg, limits[pid][0]), limits[pid][1]) for pid, deg in pose.rotate.items() if pid in limits}
    translate = {pid: move for pid, move in pose.translate.items() if pid in limits}
    mouth = pose.mouth if pose.mouth in manifest.mouths.ids() else "X"
    return pose.model_copy(update={"rotate": rotate, "translate": translate, "mouth": mouth})


def idle_poses(fps: int, duration_s: float) -> list[Pose]:
    """One pose per frame: a breathing bob that loops every 1.5 s, two blinks and one spoken phrase."""
    frames = max(1, round(duration_s * fps))
    out: list[Pose] = []
    for index in range(frames):
        t = index / fps
        phase = math.sin(2 * math.pi * t / _BOB_PERIOD_S)
        late = math.sin(2 * math.pi * (t - 0.12) / _BOB_PERIOD_S)
        mouth_index = int(t * 8)
        out.append(
            Pose(
                mouth=_IDLE_MOUTHS[mouth_index] if mouth_index < len(_IDLE_MOUTHS) else "X",
                eyes="closed" if any(a <= t < b for a, b in _IDLE_BLINKS_S) else "open",
                # The body sinks onto planted legs; head and arms follow a beat later, which reads as weight.
                translate={"body": (0.0, round(3.0 + 3.0 * phase, 3))},
                rotate={
                    "head": round(1.6 * late, 3),
                    "arm_l": round(3.0 + 3.0 * late, 3),
                    "arm_r": round(-3.0 - 3.0 * late, 3),
                    "forearm_l": round(2.0 * late, 3),
                    "forearm_r": round(-2.0 * late, 3),
                },
            )
        )
    return out


def _inline_svg(svg_text: str) -> str:
    return _XML_PROLOG.sub("", svg_text).strip()


def _scene_html(manifest: RigManifest, svg_text: str, cells: list[tuple[str, list[Pose]]], fps: int, title: str) -> str:
    problems = check_rig(manifest, svg_text)
    if problems:
        raise ValueError(f"rig {manifest.character_id} is broken: " + "; ".join(problems))
    scene = {
        "rig": manifest.to_contract(),
        "fps": fps,
        "cells": [{"frames": [clamp_pose(manifest, p).model_dump(mode="json") for p in frames]} for _, frames in cells],
    }
    data = json.dumps(scene, sort_keys=True, separators=(",", ":")).replace("</", "<\\/")
    svg = _inline_svg(svg_text)
    cell_html = "".join(
        f'<div class="rig-cell"><div class="art">{svg}</div>'
        + (f'<div class="label">{label}</div>' if label else "")
        + "</div>"
        for label, _ in cells
    )
    title_html = f'<div id="title">{title}</div>' if title else ""
    _, _, width, height = manifest.view_box
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  html, body {{ margin: 0; height: 100%; background: {BACKGROUND}; color: {INK}; overflow: hidden;
    font-family: system-ui, -apple-system, "Helvetica Neue", Arial, sans-serif; }}
  #stage {{ position: absolute; inset: 0; display: flex; flex-direction: column; }}
  #title {{ height: 9vh; display: flex; align-items: flex-end; padding: 0 3vw; font-size: 4.4vh; font-weight: 800; }}
  #cells {{ flex: 1; min-height: 0; display: grid; grid-template-columns: repeat({len(cells)}, 1fr);
    padding: 0 3vw 2vh; }}
  .rig-cell {{ display: flex; flex-direction: column; align-items: center; justify-content: center; min-width: 0;
    min-height: 0; }}
  .art {{ width: 86%; aspect-ratio: {width:g} / {height:g}; max-height: 82%; }}
  .art svg {{ display: block; width: 100%; height: 100%; overflow: visible; }}
  .label {{ height: 8vh; display: flex; align-items: center; justify-content: center; font-size: 3vh;
    font-weight: 600; }}
</style>
</head>
<body>
<div id="stage">{title_html}<div id="cells">{cell_html}</div></div>
<script>window.__rigScene = {data};</script>
<script>
{SCENE_JS.read_text(encoding="utf-8")}
</script>
</body>
</html>
"""


def pose_sheet_html(manifest: RigManifest, svg_text: str) -> str:
    """One still frame: the six sheet poses side by side on a plain background."""
    cells = [(label, [pose]) for label, pose in SHEET_POSES]
    return _scene_html(manifest, svg_text, cells, fps=1, title=f"{manifest.character_id} · rig v{manifest.version}")


def idle_html(manifest: RigManifest, svg_text: str, *, fps: int, duration_s: float) -> str:
    """The character alone: idle bob, blinks and a mouth cycle."""
    return _scene_html(manifest, svg_text, [("", idle_poses(fps, duration_s))], fps=fps, title="")


def render_pose_sheet(
    manifest: RigManifest, svg_text: str, out_png: Path, *, width: int = 1920, height: int = 1080
) -> Path:
    """Render the pose sheet to a PNG. The renderer writes video, so this renders one frame and extracts it."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise GraphicsRenderError("ffmpeg is required")
    spec = SceneSpec(html=pose_sheet_html(manifest, svg_text), width=width, height=height, fps=1, duration_s=1)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vs-rig-sheet-") as work:
        clip = Path(work) / "sheet.mp4"
        render_scene(spec, clip)
        done = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip), "-frames:v", "1", str(out_png)],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            raise GraphicsRenderError(f"ffmpeg could not extract the pose sheet: {done.stderr.strip()[-300:]}")
    return out_png


def render_idle(
    manifest: RigManifest,
    svg_text: str,
    out_mp4: Path,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    duration_s: float = 3.0,
) -> RenderResult:
    spec = SceneSpec(
        html=idle_html(manifest, svg_text, fps=fps, duration_s=duration_s),
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
    )
    return render_scene(spec, out_mp4)


def build(out_dir: Path, *, update_manifests: bool = False) -> list[Path]:
    """Render a pose sheet PNG and an idle MP4 for every shipped rig. Returns the files written to ``out_dir``.

    With ``update_manifests`` the sheet is also stored beside the rig and ``rig.json`` gets the current sha256 of
    the SVG and of that sheet, so the manifest never names a stale file.
    """
    written: list[Path] = []
    for rig_id in rig_ids():
        rig_dir = RIGS_DIR / rig_id
        raw = json.loads((rig_dir / "rig.json").read_text(encoding="utf-8"))
        manifest = RigManifest.model_validate(raw)
        svg_path = rig_dir / manifest.svg.path
        svg_text = svg_path.read_text(encoding="utf-8")
        sheet = render_pose_sheet(manifest, svg_text, out_dir / f"{rig_id}_pose_sheet.png")
        idle = render_idle(manifest, svg_text, out_dir / f"{rig_id}_idle.mp4").path
        written += [sheet, idle]
        if update_manifests:
            kept = rig_dir / manifest.pose_sheet.path
            shutil.copyfile(sheet, kept)
            raw["svg"]["sha256"] = sha256_file(svg_path)
            raw["pose_sheet"]["sha256"] = sha256_file(kept)
            (rig_dir / "rig.json").write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render pose sheets and idle loops for the shipped rigs.")
    parser.add_argument("--out", type=Path, required=True, help="folder for <id>_pose_sheet.png and <id>_idle.mp4")
    parser.add_argument("--update-manifests", action="store_true", help="store each sheet and refresh rig.json hashes")
    args = parser.parse_args(argv)
    for path in build(args.out, update_manifests=args.update_manifests):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
