"""Rig runtime: one shot of an episode as one HTML scene for the headless renderer (VS-14-003).

``shot_html`` takes a shot (``$defs/shot`` of ``docs/animation-studio/episode.schema.json``), the rigs of the
characters in it, a background and the measured timing, and returns the HTML that ``render_scene`` records.
``render_shot`` records it to a silent H.264 file. Sound is added later by the mix stage.

Who does what. Python decides everything that is a yes or no or a whole number: which primitive runs in which
frame window, which dialogue line a ``talk`` speaks, where a ``walk`` starts and ends, and every refusal. All of
that happens in ``build_shot_plan`` before a browser starts. ``shot_scene.js`` turns a frame index into angles.

Rules a caller must know:

- Frames in a shot and in the timing file are episode frames, as everywhere else in the episode file. A viseme
  ``frame`` is an episode frame too, and a viseme outside its line is refused.
- An actor stands at rest outside every action. ``idle``, ``walk`` and ``point`` move the body; when they overlap
  the one that started last is shown. ``hold`` freezes the pose its actor had one frame before the hold began.
  ``talk`` and ``blink`` go on top of whatever the body does.
- ``talk`` moves the mouth only inside a dialogue line of its actor: the line named by ``params.line_id``, or
  every line of that speaker that overlaps the action. A line with no visemes gets an open/close cycle.
- ``walk`` needs ``params.to_x`` (0 is the left edge of the picture, 1 the right edge; the feet go there) and
  takes ``params.from_x``. ``point`` takes ``params.direction`` (``left`` or ``right``) or ``params.at`` (an actor).
- A primitive this runtime cannot draw, or a parameter it does not know, is an error. Nothing is skipped.

Render the demo shot:  ``python -m video_studio.anim.shot --out <file.mp4>``
"""

from __future__ import annotations

import argparse
import base64
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationError,
)

from video_studio.anim.rig import RIGS_DIR, RigManifest, check_rig, load_rig
from video_studio.graphics.render import RenderResult, render_scene
from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_HTML_CHARS, MAX_WIDTH, SceneSpec

SCENE_JS = Path(__file__).resolve().parent / "shot_scene.js"
SUPPORTED_PRIMITIVES = ("hold", "idle", "blink", "talk", "walk", "point")
# In the episode schema, not drawn yet. Named apart so the error can say "not yet" instead of "unknown".
LATER_PRIMITIVES = ("glance", "head_tilt", "pick_up", "drop", "shake", "squash", "jump", "recoil")
ALLOWED_PARAMS: dict[str, tuple[str, ...]] = {
    "hold": (),
    "idle": (),
    "blink": (),
    "talk": ("line_id",),
    "walk": ("to_x", "from_x"),
    "point": ("direction", "at"),
}
STAGE_FILL = "#f3efe6"
GROUND_Y = 0.9  # the feet stand at this share of the canvas height
CAST_HEIGHT = 0.62  # the tallest rig in the shot is this share of the canvas height
CAST_WIDTH = 0.9  # all rigs side by side take at most this share of the canvas width
WALK_X_RANGE = (-0.5, 1.5)  # a walk may start or end outside the picture
STRIDE = 0.3  # one step covers this share of the rig's drawn width
# Our choice for a rig without the two optional Rhubarb shapes: G (F and V sounds) shows B, H (L sounds) shows C.
MOUTH_FALLBACK = {"G": "B", "H": "C"}

_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")
_DATA_URI = re.compile(r"^data:image/(png|jpeg|webp|svg\+xml);base64,[A-Za-z0-9+/]+=*$")
_IMAGE_TYPES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp", ".svg": "svg+xml"}
_XML_PROLOG = re.compile(r"^\s*<\?xml[^>]*\?>\s*")
_ACTOR_DIV = '<div class="actor" data-actor="{id}" style="left:{left}px;top:{top}px;width:{width}px;height:{height}px">'

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
MouthShape = Literal["A", "B", "C", "D", "E", "F", "G", "H", "X"]
ParamValue = StrictBool | StrictInt | StrictFloat | StrictStr
Rigs = Mapping[str, tuple[RigManifest, str]]


class ShotError(ValueError):
    """The shot cannot be drawn as written. The message says what to change, in plain words."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Camera(_Strict):
    shot_type: Literal["wide", "medium", "closeup", "insert", "over_shoulder"]
    zoom_start: float = Field(ge=0.5, le=3)
    zoom_end: float = Field(ge=0.5, le=3)
    pan_x: float = Field(default=0.0, ge=-1, le=1)
    pan_y: float = Field(default=0.0, ge=-1, le=1)


class Action(_Strict):
    actor_id: Identifier
    primitive: str  # checked by build_shot_plan, so the error can list what the runtime draws
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    params: dict[str, ParamValue] = Field(default_factory=dict)


class Dialogue(_Strict):
    line_id: Identifier
    speaker_id: Identifier
    text: str = Field(min_length=1, max_length=700)
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    emotion: str
    audio_ref: str | None
    viseme_ref: str | None = None


class Shot(_Strict):
    """``$defs/shot`` of the episode schema. Frames are episode frames."""

    shot_id: Identifier
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    background_asset_id: Identifier
    camera: Camera
    characters_present: list[Identifier]
    prop_asset_ids: list[Identifier] = Field(default_factory=list)
    actions: list[Action]
    dialogue: list[Dialogue]
    sounds: list[dict[str, JsonValue]]
    story_purpose: str = Field(min_length=5)
    editor_notes: str | None = None


class Viseme(_Strict):
    frame: int = Field(ge=0)
    shape: MouthShape


class TimingLine(_Strict):
    line_id: Identifier
    start_frame: int = Field(ge=0)
    duration_frames: int = Field(ge=1)
    words: list[dict[str, JsonValue]] = Field(default_factory=list)
    visemes: list[Viseme]


class Timing(_Strict):
    """``$defs/timing`` of the pipeline contracts: measured from the audio."""

    fps: int
    lines: list[TimingLine]


def _first_problem(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first["loc"]) or "the top level"
    return f"{where}: {first['msg']}"


def _as_shot(shot: Shot | Mapping[str, Any]) -> Shot:
    if isinstance(shot, Shot):
        return shot
    try:
        return Shot.model_validate(shot)
    except ValidationError as exc:
        raise ShotError(f"the shot does not follow the episode schema ({_first_problem(exc)})") from exc


def _as_timing(timing: Timing | Mapping[str, Any] | None) -> Timing | None:
    if timing is None or isinstance(timing, Timing):
        return timing
    try:
        return Timing.model_validate(timing)
    except ValidationError as exc:
        raise ShotError(f"the timing file does not follow the timing contract ({_first_problem(exc)})") from exc


def shot_frame_limit(fps: int) -> int:
    """The most frames one renderer call may hold at this frame rate."""
    return int(MAX_DURATION_S) * fps


def local_window(shot: Shot, start_frame: int, duration_frames: int, what: str) -> tuple[int, int]:
    """Episode frames to shot frames: ``(start, end)`` with ``end`` not included. Refuses a window outside the shot."""
    start = start_frame - shot.start_frame
    end = start + duration_frames
    if start < 0 or end > shot.duration_frames:
        last = shot.start_frame + shot.duration_frames
        raise ShotError(
            f"shot {shot.shot_id}: {what} runs over frames {start_frame} to {start_frame + duration_frames}, "
            f"outside the shot (frames {shot.start_frame} to {last})"
        )
    return start, end


def blink_closed_window(start: int, end: int, fps: int) -> tuple[int, int]:
    """The frames with closed eyes: about an eighth of a second (never under 2 frames), centred in the action."""
    length = end - start
    closed = min(length, max(2, (fps + 4) // 8))
    first = start + (length - closed) // 2
    return first, first + closed


def walk_steps(distance_px: float, rig_width_px: float, frames: int, fps: int) -> int:
    """Whole steps for a walk: one per stride of ground, at most one per quarter second, at least two."""
    fastest = max(2, frames // max(1, fps // 4))
    if distance_px < 1:
        return max(2, frames // max(1, fps // 2))  # walking on the spot: two steps a second
    return min(fastest, max(2, round(distance_px / (STRIDE * rig_width_px))))


def stage_layout(
    view_boxes: list[tuple[float, float, float, float]], canvas: tuple[int, int]
) -> list[dict[str, float]]:
    """Where each rig stands, left to right, in canvas pixels: ``left``, ``top``, ``width``, ``height``, ``home_x``.

    One scale for the whole cast, so a tall character stays taller than a short one.
    """
    width, height = canvas
    scale = min(
        CAST_HEIGHT * height / max(v[3] for v in view_boxes), CAST_WIDTH * width / sum(v[2] for v in view_boxes)
    )
    count = len(view_boxes)
    out = []
    for index, (_, _, vb_w, vb_h) in enumerate(view_boxes):
        home_x = width * (index + 1) / (count + 1)
        out.append(
            {
                "left": round(home_x - vb_w * scale / 2, 3),
                "top": round(GROUND_Y * height - vb_h * scale, 3),
                "width": round(vb_w * scale, 3),
                "height": round(vb_h * scale, 3),
                "home_x": round(home_x, 3),
            }
        )
    return out


def _number(where: str, name: str, value: ParamValue) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ShotError(f"{where}: params.{name} must be a number, got {value!r}")
    return float(value)


def _stage_x(where: str, name: str, value: ParamValue, canvas_width: int) -> float:
    share = _number(where, name, value)
    low, high = WALK_X_RANGE
    if not low <= share <= high:
        raise ShotError(
            f"{where}: params.{name} is {share:g}; it must be from {low:g} to {high:g} (0 is the left edge)"
        )
    return round(share * canvas_width, 3)


def _line_cues(shot: Shot, line: Dialogue, timing: Timing | None, mouths: set[str]) -> list[list[int | str]] | None:
    """Mouth cues of one line in shot frames, or None when the line has no visemes (the runtime then cycles)."""
    measured = next((t for t in timing.lines if t.line_id == line.line_id), None) if timing else None
    if measured is None or not measured.visemes:
        return None
    where = f"shot {shot.shot_id}: line {line.line_id}"
    if (measured.start_frame, measured.duration_frames) != (line.start_frame, line.duration_frames):
        raise ShotError(
            f"{where} starts at frame {line.start_frame} for {line.duration_frames} frames in the shot, but the "
            f"timing file says frame {measured.start_frame} for {measured.duration_frames}. Run the timing stage again"
        )
    end = line.start_frame + line.duration_frames
    cues: list[list[int | str]] = []
    for viseme in sorted(measured.visemes, key=lambda v: v.frame):
        if not line.start_frame <= viseme.frame < end:
            raise ShotError(
                f"{where} has a mouth shape at frame {viseme.frame}, outside the line (frames {line.start_frame} "
                f"to {end}). Viseme frames are episode frames, not frames counted from the start of the line"
            )
        shape = viseme.shape if viseme.shape in mouths else MOUTH_FALLBACK.get(viseme.shape, "X")
        cues.append([viseme.frame - shot.start_frame, shape])
    return cues


def _check_primitive(where: str, action: Action) -> None:
    can = ", ".join(SUPPORTED_PRIMITIVES)
    if action.primitive in LATER_PRIMITIVES:
        raise ShotError(f"{where}: the rig runtime cannot draw '{action.primitive}' yet. It can draw: {can}")
    if action.primitive not in SUPPORTED_PRIMITIVES:
        raise ShotError(f"{where}: '{action.primitive}' is not an action primitive. The rig runtime can draw: {can}")
    allowed = ALLOWED_PARAMS[action.primitive]
    for name in action.params:
        if name not in allowed:
            takes = "takes " + " and ".join(f"params.{a}" for a in allowed) if allowed else "takes no params"
            raise ShotError(f"{where}: {action.primitive} does not know params.{name}. It {takes}")


def build_shot_plan(
    shot: Shot | Mapping[str, Any],
    rigs: Rigs,
    timing: Timing | Mapping[str, Any] | None,
    canvas: tuple[int, int],
    fps: int,
) -> dict[str, Any]:
    """Check the whole shot and return the data ``shot_scene.js`` poses from. Raises ShotError; starts no browser."""
    shot = _as_shot(shot)
    timing = _as_timing(timing)
    sid = f"shot {shot.shot_id}"
    width, height = canvas
    if not (2 <= width <= MAX_WIDTH and 2 <= height <= MAX_HEIGHT) or width % 2 or height % 2:
        raise ShotError(f"{sid}: canvas {width}x{height} must be even numbers up to {MAX_WIDTH}x{MAX_HEIGHT}")
    if not 1 <= fps <= MAX_FPS:
        raise ShotError(f"{sid}: {fps} frames a second is outside what the renderer takes (1 to {MAX_FPS})")
    if timing is not None and timing.fps != fps:
        raise ShotError(
            f"{sid}: the timing file was measured at {timing.fps} frames a second, the shot renders at {fps}"
        )
    if shot.duration_frames > shot_frame_limit(fps):
        raise ShotError(
            f"{sid} is {shot.duration_frames} frames long. One render holds at most {shot_frame_limit(fps)} frames "
            f"({MAX_DURATION_S:g} seconds at {fps} frames a second). Split the shot"
        )
    cast = shot.characters_present
    if not cast:
        raise ShotError(f"{sid} has no characters_present, so there is no rig to pose")
    if len(set(cast)) != len(cast):
        raise ShotError(f"{sid} lists a character twice in characters_present")
    for character in cast:
        if character not in rigs:
            raise ShotError(f"{sid}: no rig was given for character {character}")
        problems = check_rig(*rigs[character])
        if problems:
            raise ShotError(f"{sid}: the rig of {character} is broken: " + "; ".join(problems))
    # Every action is checked before any plan is built, so one bad action stops the shot whatever its position.
    for number, action in enumerate(shot.actions, start=1):
        where = f"{sid}: action {number} ({action.primitive} for {action.actor_id})"
        if action.actor_id not in cast:
            raise ShotError(f"{where} names an actor that is not in characters_present")
        _check_primitive(where, action)

    slots = stage_layout([tuple(rigs[c][0].view_box) for c in cast], canvas)
    home = {c: slots[i]["home_x"] for i, c in enumerate(cast)}
    actors = []
    for index, character in enumerate(cast):
        manifest = rigs[character][0]
        mouths = set(manifest.mouths.ids())
        body: list[dict[str, Any]] = []
        talk: list[dict[str, Any]] = []
        blink: list[dict[str, Any]] = []
        for number, action in enumerate(shot.actions, start=1):
            if action.actor_id != character:
                continue
            where = f"{sid}: action {number} ({action.primitive} for {character})"
            start, end = local_window(shot, action.start_frame, action.duration_frames, f"action {number}")
            params = action.params
            if action.primitive == "blink":
                closed = blink_closed_window(start, end, fps)
                blink.append({"start": start, "end": end, "closed_start": closed[0], "closed_end": closed[1]})
            elif action.primitive == "talk":
                mine = [d for d in shot.dialogue if d.speaker_id == character]
                if "line_id" in params:
                    lines = [d for d in mine if d.line_id == params["line_id"]]
                    if not lines:
                        raise ShotError(f"{where}: this shot has no line {params['line_id']!r} spoken by {character}")
                else:
                    lines = [
                        d
                        for d in mine
                        if d.start_frame < action.start_frame + action.duration_frames
                        and action.start_frame < d.start_frame + d.duration_frames
                    ]
                    if not lines:
                        raise ShotError(f"{where}: {character} has no dialogue line during these frames to speak")
                spoken = []
                for line in sorted(lines, key=lambda d: d.start_frame):
                    line_start, line_end = local_window(shot, line.start_frame, line.duration_frames, line.line_id)
                    cues = _line_cues(shot, line, timing, mouths)
                    spoken.append({"line_id": line.line_id, "start": line_start, "end": line_end, "cues": cues})
                talk.append({"start": start, "end": end, "lines": spoken})
            elif action.primitive == "walk":
                if "to_x" not in params:
                    raise ShotError(f"{where}: a walk needs params.to_x: where the feet go, 0 (left edge) to 1 (right)")
                segment = {"primitive": "walk", "start": start, "end": end}
                segment["to_x"] = _stage_x(where, "to_x", params["to_x"], width)
                if "from_x" in params:
                    segment["from_x"] = _stage_x(where, "from_x", params["from_x"], width)
                body.append(segment)
            elif action.primitive == "point":
                if "direction" in params and "at" in params:
                    raise ShotError(f"{where}: give params.direction or params.at, not both")
                if "at" in params:
                    target = params["at"]
                    if target not in cast or target == character:
                        raise ShotError(f"{where}: params.at must name another character in the shot, got {target!r}")
                    side = "r" if home[target] > home[character] else "l"
                elif "direction" in params:
                    if params["direction"] not in ("left", "right"):
                        raise ShotError(f"{where}: params.direction must be 'left' or 'right'")
                    side = "r" if params["direction"] == "right" else "l"
                else:
                    side = "l" if home[character] > width / 2 else "r"  # towards the middle of the picture
                body.append({"primitive": "point", "start": start, "end": end, "side": side})
            else:
                body.append({"primitive": action.primitive, "start": start, "end": end})
        body.sort(key=lambda s: s["start"])  # stable: equal starts keep the order of the action list
        position = home[character]
        start_x: float | None = None
        last_walk_end = 0
        for segment in body:
            if segment["primitive"] != "walk":
                continue
            if segment["start"] < last_walk_end:
                raise ShotError(f"{sid}: {character} has two walks at the same time. One must end before the next")
            last_walk_end = segment["end"]
            segment.setdefault("from_x", position)
            if start_x is None:
                start_x = segment["from_x"]
            position = segment["to_x"]
            distance = abs(segment["to_x"] - segment["from_x"])
            segment["steps"] = walk_steps(distance, slots[index]["width"], segment["end"] - segment["start"], fps)
        actors.append(
            {
                "id": character,
                "rig": manifest.to_contract(),
                "box": {k: slots[index][k] for k in ("left", "top", "width", "height")},
                "home_x": home[character],
                "start_x": home[character] if start_x is None else start_x,
                # The hand nearer the middle of the picture does the talking.
                "gesture_side": "l" if home[character] > width / 2 else "r",
                "body": body,
                "talk": talk,
                "blink": blink,
            }
        )
    return {
        "shot_id": shot.shot_id,
        "fps": fps,
        "frames": shot.duration_frames,
        "canvas": [width, height],
        "camera": shot.camera.model_dump(mode="json", exclude={"shot_type"}),
        "cycle_step": max(1, (fps + 6) // 12),  # the open/close cycle changes shape 12 times a second
        "actors": actors,
    }


def _background(background: str | Path) -> tuple[str, str]:
    """``(fill colour, image data URI or "")`` from a ``#rrggbb`` colour, an image data URI or an image file."""
    if isinstance(background, Path):
        kind = _IMAGE_TYPES.get(background.suffix.lower())
        if kind is None:
            raise ShotError(f"background file {background.name} must be one of: " + ", ".join(sorted(_IMAGE_TYPES)))
        if not background.is_file():
            raise ShotError(f"background file {background} does not exist")
        return STAGE_FILL, f"data:image/{kind};base64," + base64.b64encode(background.read_bytes()).decode("ascii")
    if _COLOUR.match(background):
        return background, ""
    if _DATA_URI.match(background):
        return STAGE_FILL, background
    if not background.startswith("data:") and Path(background).suffix.lower() in _IMAGE_TYPES:
        return _background(Path(background))
    raise ShotError("the background must be a colour like #f3efe6, an image file path, or a base64 image data URI")


def shot_html(
    shot: Shot | Mapping[str, Any],
    rigs: Rigs,
    background: str | Path,
    timing: Timing | Mapping[str, Any] | None,
    canvas: tuple[int, int],
    fps: int,
) -> str:
    """One shot as an HTML scene: a background, the rigs of ``characters_present`` left to right, and the runtime.

    ``rigs`` maps a character id to ``(manifest, svg text)``. ``background`` is a ``#rrggbb`` colour, an image file
    or an image data URI. ``timing`` may be None; every line then gets the open/close mouth cycle.
    """
    plan = build_shot_plan(shot, rigs, timing, canvas, fps)
    fill, image = _background(background)
    width, height = canvas
    data = json.dumps(plan, sort_keys=True, separators=(",", ":")).replace("</", "<\\/")
    actors_html = "".join(
        _ACTOR_DIV.format(id=actor["id"], **actor["box"]) + _XML_PROLOG.sub("", rigs[actor["id"]][1]).strip() + "</div>"
        for actor in plan["actors"]
    )
    image_html = f'<img id="bg" alt="" src="{image}">' if image else ""
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  html, body {{ margin: 0; width: 100%; height: 100%; overflow: hidden; background: {fill}; }}
  #world {{ position: absolute; left: 0; top: 0; width: {width}px; height: {height}px; transform-origin: 0 0;
    background: {fill}; }}
  #bg {{ position: absolute; left: 0; top: 0; width: 100%; height: 100%; object-fit: cover; display: block; }}
  .actor {{ position: absolute; }}
  .actor svg {{ display: block; width: 100%; height: 100%; overflow: visible; }}
</style>
</head>
<body>
<div id="world">{image_html}{actors_html}</div>
<script>window.__shotScene = {data};</script>
<script>
{SCENE_JS.read_text(encoding="utf-8")}
</script>
</body>
</html>
"""
    if len(html) > MAX_HTML_CHARS:
        raise ShotError(
            f"shot {plan['shot_id']}: the scene is {len(html)} characters and the renderer takes at most "
            f"{MAX_HTML_CHARS}. The background image is the usual cause: use a smaller or more compressed file"
        )
    return html


def render_shot(
    shot: Shot | Mapping[str, Any],
    rigs: Rigs,
    background: str | Path,
    timing: Timing | Mapping[str, Any] | None,
    canvas: tuple[int, int],
    fps: int,
    out_path: Path,
    *,
    timeout_s: float = 1800.0,
) -> Path:
    """Render the shot to a silent ``.mp4`` with exactly ``duration_frames`` frames. Returns the file written."""
    shot = _as_shot(shot)
    html = shot_html(shot, rigs, background, timing, canvas, fps)
    spec = SceneSpec(html=html, width=canvas[0], height=canvas[1], fps=fps, duration_s=shot.duration_frames / fps)
    if spec.frame_count != shot.duration_frames:
        raise ShotError(f"shot {shot.shot_id}: the renderer would write {spec.frame_count} frames, not the shot's")
    result: RenderResult = render_scene(spec, Path(out_path), timeout_s=timeout_s)
    return result.path


def demo_shot() -> tuple[Shot, Timing]:
    """A 6 second shot at 24 fps with all six primitives.

    bobbin speaks from visemes, stilt answers on the fallback cycle, tuff walks in, points and holds the point.
    """

    def act(actor: str, primitive: str, start: int, frames: int, **params: ParamValue) -> dict[str, Any]:
        return {
            "actor_id": actor,
            "primitive": primitive,
            "start_frame": start,
            "duration_frames": frames,
            "params": params,
        }

    def line(line_id: str, speaker: str, text: str, start: int, frames: int) -> dict[str, Any]:
        timed = {"line_id": line_id, "speaker_id": speaker, "text": text, "start_frame": start}
        return timed | {"duration_frames": frames, "emotion": "neutral", "audio_ref": None}

    shot = Shot.model_validate(
        {
            "shot_id": "demo_shot",
            "start_frame": 0,
            "duration_frames": 144,
            "background_asset_id": "demo_bg",
            "camera": {"shot_type": "wide", "zoom_start": 1.0, "zoom_end": 1.06},
            "characters_present": ["bobbin", "stilt", "tuff"],
            "actions": [
                act("bobbin", "idle", 0, 144),
                act("bobbin", "talk", 6, 56, line_id="line_a"),
                act("bobbin", "blink", 84, 8),
                act("stilt", "idle", 0, 144),
                act("stilt", "blink", 30, 8),
                act("stilt", "talk", 68, 58),
                act("tuff", "walk", 0, 66, from_x=1.14, to_x=0.78),
                act("tuff", "idle", 66, 78),
                act("tuff", "blink", 78, 8),
                act("tuff", "point", 98, 42, at="stilt"),
                act("tuff", "hold", 122, 22),  # keeps pointing to the end of the shot
            ],
            "dialogue": [
                line("line_a", "bobbin", "Heat always moves from hot to cold.", 6, 56),
                line("line_b", "stilt", "So my tea is warming the room?", 68, 58),
            ],
            "sounds": [],
            "story_purpose": "Demo of the six primitives of the rig runtime",
        }
    )
    shapes = "BCDCBAEFBCDCAXBDCBEFBCDBAX"
    visemes = [{"frame": 6 + 2 * i, "shape": s} for i, s in enumerate(shapes)]
    timing = Timing.model_validate(
        {"fps": 24, "lines": [{"line_id": "line_a", "start_frame": 6, "duration_frames": 56, "visemes": visemes}]}
    )
    return shot, timing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render the rig runtime demo shot (1920x1080, 24 fps, 6 s, silent).")
    parser.add_argument("--out", type=Path, required=True, help="the .mp4 file to write")
    args = parser.parse_args(argv)
    shot, timing = demo_shot()
    rigs = {name: load_rig(RIGS_DIR / name) for name in shot.characters_present}
    print(render_shot(shot, rigs, "#dfe9ef", timing, (1920, 1080), 24, args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
