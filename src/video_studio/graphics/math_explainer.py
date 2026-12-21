"""Math-explainer scene builder (VS-15-005).

An author writes a ``MathExplainerScene``: model inputs (link lengths, keyframe poses), word anchors into the
narration, typeset LaTeX steps and readout labels. The builder runs ``math_model`` and writes a per-scene
``values.json``. The browser template reads that file and nothing else.

Structural guardrail: authored text may not contain any digit or other numeric character. Every number that
appears on screen is written as a ``[[key]]`` placeholder that must name a key of the computed display table.
Digits in authored text are therefore rejected before any browser starts.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio.align import Word
from video_studio.graphics.math_model import TwoLinkArm, deg, rad, smoothstep
from video_studio.graphics.scene import MAX_PARAMS_BYTES, SceneSpec

TEMPLATE_ID = "math_explainer"
SCHEMA = "math_explainer/1"
WIDTH = 1920
HEIGHT = 1080
MAX_KEYFRAMES = 12
MAX_TYPESETS = 2
MAX_STEPS = 8
MAX_READOUTS = 6
SINGULAR_RELATIVE_TOL = 0.01
PLOT_STEP_DEG = 2
PLACEHOLDER = re.compile(r"\[\[([a-z][a-z0-9_]*)\]\]")

FIELD_COLORS: dict[str, str] = {
    "theta_s_deg": "#ff9f1c",
    "theta_e_deg": "#2ec4b6",
    "x": "#ef476f",
    "y": "#a8e063",
    "det": "#9d7cff",
    "singular": "#f2f2f2",
}
DISPLAY_PRECISION: dict[str, int] = {
    "j11": 2,
    "j12": 2,
    "j21": 2,
    "j22": 2,
    "det": 2,
    "x": 2,
    "y": 2,
    "theta_s_deg": 1,
    "theta_e_deg": 1,
    "l1": 2,
    "l2": 2,
}
DISPLAY_KEYS = frozenset(DISPLAY_PRECISION)
READOUT_PRECISION: dict[str, int] = {"theta_s_deg": 1, "theta_e_deg": 1, "x": 2, "y": 2, "det": 3}
ReadoutField = Literal["theta_s_deg", "theta_e_deg", "x", "y", "det", "singular"]
Degrees = Annotated[float, Field(ge=-360, le=360, allow_inf_nan=False)]
Length = Annotated[float, Field(ge=0.1, le=10, allow_inf_nan=False)]
Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]


def _assert_no_numbers(text: str, where: str) -> None:
    for ch in text:
        if unicodedata.category(ch) in ("Nd", "No", "Nl"):
            raise ValueError(
                f"{where}: numeric character {ch!r} is not allowed in authored text; show values with [[key]]"
            )


def _strip_placeholders(text: str) -> str:
    return PLACEHOLDER.sub("", text)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Anchor(_Strict):
    """A narration word. ``occurrence`` picks the nth time the word is spoken (1-based)."""

    word: str = Field(min_length=1, max_length=40)
    occurrence: int = Field(default=1, ge=1, le=50)

    @field_validator("word")
    @classmethod
    def _word(cls, value: str) -> str:
        _assert_no_numbers(value, "anchor word")
        return value


class LinkLengths(_Strict):
    l1: Length
    l2: Length


class Keyframe(_Strict):
    """Arm pose reached at the start of ``at``. Poses ease between keyframes; the arm never jumps."""

    at: Anchor
    theta_s_deg: Degrees
    theta_e_deg: Degrees


class TypesetStep(_Strict):
    """Show ``latex`` from the start of ``at``. Each step replaces the previous one with a short crossfade."""

    at: Anchor
    latex: str = Field(min_length=1, max_length=400)

    @model_validator(mode="after")
    def _latex(self) -> TypesetStep:
        _check_latex(self.latex)
        return self


class Typeset(_Strict):
    id: Identifier
    steps: tuple[TypesetStep, ...] = Field(min_length=1, max_length=MAX_STEPS)


class Readout(_Strict):
    field: ReadoutField
    label: str = Field(min_length=1, max_length=40)

    @field_validator("label")
    @classmethod
    def _label(cls, value: str) -> str:
        _assert_no_numbers(value, "readout label")
        return value


class PlotSpec(_Strict):
    title: str = Field(min_length=1, max_length=80)
    x_label: str = Field(min_length=1, max_length=40)
    y_label: str = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def _text(self) -> PlotSpec:
        for name in ("title", "x_label", "y_label"):
            _assert_no_numbers(getattr(self, name), f"plot {name}")
        return self


def _check_latex(latex: str) -> None:
    _assert_no_numbers(_strip_placeholders(latex), "latex")
    for key in PLACEHOLDER.findall(latex):
        if key not in DISPLAY_KEYS:
            raise ValueError(f"latex refers to unknown value [[{key}]]; available: {sorted(DISPLAY_KEYS)}")


class MathExplainerScene(_Strict):
    topic: str = Field(min_length=1, max_length=120)
    links: LinkLengths
    keyframes: tuple[Keyframe, ...] = Field(min_length=1, max_length=MAX_KEYFRAMES)
    display_keyframe: int = Field(default=0, ge=0)
    typesets: tuple[Typeset, ...] = Field(min_length=1, max_length=MAX_TYPESETS)
    readouts: tuple[Readout, ...] = Field(min_length=1, max_length=MAX_READOUTS)
    plot: PlotSpec

    @field_validator("topic")
    @classmethod
    def _topic(cls, value: str) -> str:
        _assert_no_numbers(value, "topic")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> MathExplainerScene:
        ids = [typeset.id for typeset in self.typesets]
        if len(set(ids)) != len(ids):
            raise ValueError("typeset ids must be unique")
        if self.display_keyframe >= len(self.keyframes):
            raise ValueError("display_keyframe is outside the keyframes")
        return self


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _anchor_ms(anchor: Anchor, words: Sequence[Word]) -> int:
    target = _norm(anchor.word)
    hits = [word for word in words if _norm(word.text) == target]
    if len(hits) < anchor.occurrence:
        raise ValueError(f"anchor word {anchor.word!r} (occurrence {anchor.occurrence}) is not in the narration")
    return hits[anchor.occurrence - 1].start_ms


def _format(value: float, precision: int) -> str:
    rounded = round(value, precision)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:.{precision}f}"


def _pose_at(times_ms: list[int], poses: list[tuple[float, float]], t_ms: float) -> tuple[float, float]:
    if t_ms <= times_ms[0]:
        return poses[0]
    if t_ms >= times_ms[-1]:
        return poses[-1]
    for k in range(len(times_ms) - 1):
        if times_ms[k] <= t_ms < times_ms[k + 1]:
            s = smoothstep((t_ms - times_ms[k]) / (times_ms[k + 1] - times_ms[k]))
            a, b = poses[k], poses[k + 1]
            return a[0] + (b[0] - a[0]) * s, a[1] + (b[1] - a[1]) * s
    raise AssertionError("unreachable: keyframe segments cover the timeline")


def build_values(
    scene: MathExplainerScene,
    words: Sequence[Word],
    *,
    fps: int,
    duration_s: float,
) -> dict:
    """Run the model over the timeline and return the values.json document."""
    if not (1 <= fps <= 60) or not (0 < duration_s <= 20):
        raise ValueError("fps must be 1..60 and duration_s 0..20 seconds for a math-explainer scene")
    frame_count = max(1, round(duration_s * fps))
    arm = TwoLinkArm(scene.links.l1, scene.links.l2)

    times = [_anchor_ms(kf.at, words) for kf in scene.keyframes]
    if any(b <= a for a, b in zip(times, times[1:], strict=False)):
        raise ValueError("keyframe anchors must be strictly increasing in narration time")
    if times[-1] >= duration_s * 1000:
        raise ValueError("a keyframe anchor falls after the end of the scene")
    poses = [(rad(kf.theta_s_deg), rad(kf.theta_e_deg)) for kf in scene.keyframes]
    tolerance = SINGULAR_RELATIVE_TOL * scene.links.l1 * scene.links.l2

    frames: dict[str, list[float | int]] = {
        "theta_s_deg": [],
        "theta_e_deg": [],
        "x": [],
        "y": [],
        "elbow_x": [],
        "elbow_y": [],
        "det": [],
        "singular": [],
    }
    for index in range(frame_count):
        theta_s, theta_e = _pose_at(times, poses, index * 1000 / fps)
        point = arm.forward(theta_s, theta_e)
        elbow = arm.elbow(theta_s)
        frames["theta_s_deg"].append(round(deg(theta_s), 6))
        frames["theta_e_deg"].append(round(deg(theta_e), 6))
        frames["x"].append(round(point.x, 6))
        frames["y"].append(round(point.y, 6))
        frames["elbow_x"].append(round(elbow.x, 6))
        frames["elbow_y"].append(round(elbow.y, 6))
        frames["det"].append(round(arm.determinant(theta_s, theta_e), 6))
        frames["singular"].append(int(arm.is_singular(theta_e, tolerance)))

    shown_s, shown_e = poses[scene.display_keyframe]
    shown_point = arm.forward(shown_s, shown_e)
    jac = arm.jacobian(shown_s, shown_e)
    display_values = {
        "j11": jac[0][0],
        "j12": jac[0][1],
        "j21": jac[1][0],
        "j22": jac[1][1],
        "det": arm.determinant(shown_s, shown_e),
        "x": shown_point.x,
        "y": shown_point.y,
        "theta_s_deg": deg(shown_s),
        "theta_e_deg": deg(shown_e),
        "l1": scene.links.l1,
        "l2": scene.links.l2,
    }
    display = {key: _format(value, DISPLAY_PRECISION[key]) for key, value in display_values.items()}

    typesets = []
    for typeset in scene.typesets:
        states = []
        for step in typeset.steps:
            text = PLACEHOLDER.sub(lambda m: display[m.group(1)], step.latex)
            states.append(
                {
                    "t_ms": _anchor_ms(step.at, words),
                    "anchor": step.at.word,
                    "occurrence": step.at.occurrence,
                    "latex": text,
                }
            )
        if any(b["t_ms"] < a["t_ms"] for a, b in zip(states, states[1:], strict=False)):
            raise ValueError(f"typeset {typeset.id!r} steps must follow narration order")
        typesets.append({"id": typeset.id, "states": states})

    plot_x = [float(v) for v in range(0, 361, PLOT_STEP_DEG)]
    plot_y = [arm.determinant(shown_s, rad(v)) for v in plot_x]
    bound = scene.links.l1 * scene.links.l2
    values = {
        "schema": SCHEMA,
        "template": TEMPLATE_ID,
        "topic": scene.topic,
        "width": WIDTH,
        "height": HEIGHT,
        "fps": fps,
        "frame_count": frame_count,
        "duration_s": duration_s,
        "links": {"l1": scene.links.l1, "l2": scene.links.l2},
        "view": {"scale": round(380 / (scene.links.l1 + scene.links.l2), 6)},
        "display": display,
        "colors": FIELD_COLORS,
        "readouts": [
            {
                "field": readout.field,
                "label": readout.label,
                "color": FIELD_COLORS[readout.field],
                "precision": READOUT_PRECISION.get(readout.field, 0),
            }
            for readout in scene.readouts
        ],
        "frames": frames,
        "typesets": typesets,
        "plot": {
            "title": scene.plot.title,
            "x_label": scene.plot.x_label,
            "y_label": scene.plot.y_label,
            "x_min": 0,
            "x_max": 360,
            "y_min": round(-bound, 6),
            "y_max": round(bound, 6),
            "x": plot_x,
            "y": [round(v, 6) for v in plot_y],
            "x_ticks": [{"v": v, "label": str(v)} for v in (0, 90, 180, 270, 360)],
            "y_ticks": [
                {"v": round(-bound, 6), "label": _format(-bound, 2)},
                {"v": 0, "label": _format(0, 2)},
                {"v": round(bound, 6), "label": _format(bound, 2)},
            ],
        },
    }
    return values


def write_values(values: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    return path


def compile_math_explainer(
    scene: MathExplainerScene,
    words: Sequence[Word],
    *,
    out_dir: Path,
    fps: int = 30,
    duration_s: float = 6.0,
) -> SceneSpec:
    """Write values.json under ``out_dir`` and bind the template to what that file says.

    The stored document is verified against an independent recomputation before any spec is returned, so a scene
    whose displayed numbers do not verify is rejected at build time (VS-15-006).
    """
    from video_studio.graphics.math_verify import verify_values

    values = build_values(scene, words, fps=fps, duration_s=duration_s)
    path = write_values(values, Path(out_dir) / "values.json")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    verify_values(scene, words, loaded, fps=fps, duration_s=duration_s)
    if len(json.dumps(loaded).encode()) > MAX_PARAMS_BYTES:
        raise ValueError("math-explainer values exceed the scene parameter budget; shorten the scene")
    return SceneSpec(
        template=TEMPLATE_ID,
        params=loaded,
        width=WIDTH,
        height=HEIGHT,
        fps=fps,
        duration_s=duration_s,
    )
