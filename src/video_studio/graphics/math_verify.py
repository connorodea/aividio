"""Independent numeric verifier for math-explainer scenes (VS-15-006).

Recomputes every value a math-explainer scene shows from the scene parameters and the narration timing, then compares
the result with ``values.json``. This module is a second implementation, not a re-run of the renderer's model:

- It does not import ``math_model`` or the builder's helpers. Forward kinematics uses complex exponentials, the
  Jacobian is a central finite difference of that forward map, angles are converted with an explicit ``pi / 180``,
  anchors are matched with their own normalisation and the pose easing is written as ``3s^2 - 2s^3``.
- A stored value passes when it is within the tolerance implied by what is displayed: half a unit in the last
  displayed decimal for on-screen values, and ``STORAGE_TOL`` for stored series that are drawn but not printed.
- Structure is checked as well: unknown keys in ``values.json`` are rejected, since an extra key is an unchecked place
  for a number to hide. Every number that appears in a LaTeX string must be one of the display values.

``compile_math_explainer`` calls ``verify_values`` on the document it has just written, so a scene whose values do not
verify is never turned into a ``SceneSpec``.
"""

from __future__ import annotations

import bisect
import cmath
import json
import math
import re
from collections.abc import Sequence
from pathlib import Path

from video_studio.align import Word
from video_studio.graphics.math_explainer import (
    DISPLAY_PRECISION,
    FIELD_COLORS,
    HEIGHT,
    PLACEHOLDER,
    PLOT_STEP_DEG,
    READOUT_PRECISION,
    SCHEMA,
    SINGULAR_RELATIVE_TOL,
    TEMPLATE_ID,
    WIDTH,
    MathExplainerScene,
    _assert_no_numbers,
    _check_latex,
)

STORAGE_TOL = 1e-6
FRAME_FIELDS = ("theta_s_deg", "theta_e_deg", "x", "y", "elbow_x", "elbow_y", "det")
TOP_KEYS = frozenset(
    {
        "schema",
        "template",
        "topic",
        "width",
        "height",
        "fps",
        "frame_count",
        "duration_s",
        "links",
        "view",
        "display",
        "colors",
        "readouts",
        "frames",
        "typesets",
        "plot",
    }
)
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


class NumericVerificationError(ValueError):
    """At least one displayed or stored value does not match the independent recomputation."""

    def __init__(self, scene: str, mismatches: Sequence[str]) -> None:
        self.scene = scene
        self.mismatches = tuple(mismatches)
        detail = "; ".join(self.mismatches)
        super().__init__(
            f"numeric verification failed for scene {scene!r} ({len(self.mismatches)} mismatch(es)): {detail}"
        )


def _display_tolerance(precision: int) -> float:
    return 0.5 * 10**-precision + 1e-9


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _shown(text: object, precision: int) -> float | None:
    """Parse an on-screen string that must have exactly ``precision`` decimals."""
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r"-?\d+(?:\.(\d+))?", text)
    if match is None:
        return None
    decimals = len(match.group(1) or "")
    if decimals != precision:
        return None
    return float(text)


def _key(text: str) -> str:
    return "".join(ch for ch in text.lower() if "a" <= ch <= "z" or "0" <= ch <= "9")


def _anchor_ms(word: str, occurrence: int, words: Sequence[Word]) -> int:
    hits = [item.start_ms for item in words if _key(item.text) == _key(word)]
    if len(hits) < occurrence:
        raise ValueError(f"anchor word {word!r} (occurrence {occurrence}) is not in the narration")
    return hits[occurrence - 1]


def _tip(l1: float, l2: float, theta_s: float, theta_e: float) -> tuple[float, float]:
    z = l1 * cmath.exp(1j * theta_s) + l2 * cmath.exp(1j * (theta_s + theta_e))
    return z.real, z.imag


def _elbow(l1: float, theta_s: float) -> tuple[float, float]:
    z = l1 * cmath.exp(1j * theta_s)
    return z.real, z.imag


def _jacobian(l1: float, l2: float, theta_s: float, theta_e: float) -> tuple[float, float, float, float]:
    """(j11, j12, j21, j22) by central differences of the tip position: j11 = dx/ds, j12 = dx/de, and so on."""
    h = 1e-6
    xs_plus, ys_plus = _tip(l1, l2, theta_s + h, theta_e)
    xs_minus, ys_minus = _tip(l1, l2, theta_s - h, theta_e)
    xe_plus, ye_plus = _tip(l1, l2, theta_s, theta_e + h)
    xe_minus, ye_minus = _tip(l1, l2, theta_s, theta_e - h)
    return (
        (xs_plus - xs_minus) / (2 * h),
        (xe_plus - xe_minus) / (2 * h),
        (ys_plus - ys_minus) / (2 * h),
        (ye_plus - ye_minus) / (2 * h),
    )


def _det(jac: tuple[float, float, float, float]) -> float:
    j11, j12, j21, j22 = jac
    return j11 * j22 - j12 * j21


def _pose_at(times: list[int], poses: list[tuple[float, float]], t_ms: float) -> tuple[float, float]:
    if t_ms <= times[0]:
        return poses[0]
    if t_ms >= times[-1]:
        return poses[-1]
    k = bisect.bisect_right(times, t_ms) - 1
    s = (t_ms - times[k]) / (times[k + 1] - times[k])
    eased = 3 * s * s - 2 * s * s * s
    (a_s, a_e), (b_s, b_e) = poses[k], poses[k + 1]
    return a_s + (b_s - a_s) * eased, a_e + (b_e - a_e) * eased


def _to_deg(radians: float) -> float:
    return radians * 180 / math.pi


def _to_rad(degrees: float) -> float:
    return math.pi * degrees / 180


def _expected_frames(
    scene: MathExplainerScene, times: list[int], poses: list[tuple[float, float]], fps: int, frame_count: int
) -> dict[str, list[float]]:
    l1, l2 = scene.links.l1, scene.links.l2
    out: dict[str, list[float]] = {name: [] for name in (*FRAME_FIELDS, "singular")}
    for index in range(frame_count):
        theta_s, theta_e = _pose_at(times, poses, 1000.0 * index / fps)
        det = _det(_jacobian(l1, l2, theta_s, theta_e))
        x, y = _tip(l1, l2, theta_s, theta_e)
        ex, ey = _elbow(l1, theta_s)
        out["theta_s_deg"].append(_to_deg(theta_s))
        out["theta_e_deg"].append(_to_deg(theta_e))
        out["x"].append(x)
        out["y"].append(y)
        out["elbow_x"].append(ex)
        out["elbow_y"].append(ey)
        out["det"].append(det)
        out["singular"].append(1 if abs(det) <= SINGULAR_RELATIVE_TOL * l1 * l2 else 0)
    return out


def _authored_text_problems(scene: MathExplainerScene) -> list[str]:
    """Re-run the digit guardrail on the scene itself, so a scene built past pydantic validation still fails here."""
    texts = [
        ("topic", scene.topic),
        ("plot title", scene.plot.title),
        ("plot x label", scene.plot.x_label),
        ("plot y label", scene.plot.y_label),
    ]
    texts += [(f"readout {readout.field!r} label", readout.label) for readout in scene.readouts]
    texts += [(f"anchor word {kf.at.word!r}", kf.at.word) for kf in scene.keyframes]
    for typeset in scene.typesets:
        for step in typeset.steps:
            texts.append((f"typeset {typeset.id!r} anchor word {step.at.word!r}", step.at.word))
    found: list[str] = []
    for where, text in texts:
        try:
            _assert_no_numbers(text, where)
        except ValueError as error:
            found.append(str(error))
    for typeset in scene.typesets:
        for number, step in enumerate(typeset.steps, start=1):
            try:
                _check_latex(step.latex)
            except ValueError as error:
                found.append(f"typeset {typeset.id!r} step {number}: {error}")
    return found


def _first_mismatch(problems: list[str], where: str, stored: object, expected: Sequence[float], tol: float) -> None:
    if not isinstance(stored, list) or len(stored) != len(expected):
        count = len(stored) if isinstance(stored, list) else None
        problems.append(f"{where} has {count} entries, expected {len(expected)}")
        return
    for index, (value, want) in enumerate(zip(stored, expected, strict=True)):
        if not _is_number(value) or not abs(value - want) <= tol:
            problems.append(f"{where}[{index}] is {value!r}, recomputed {want:.9g} (tolerance ±{tol:.3g})")
            return


def verify_values(
    scene: MathExplainerScene,
    words: Sequence[Word],
    values: dict,
    *,
    fps: int,
    duration_s: float,
) -> None:
    """Recompute every displayed value of ``scene`` and raise ``NumericVerificationError`` on any mismatch."""
    name = scene.topic
    problems: list[str] = []
    problems.extend(_authored_text_problems(scene))
    if set(values) != TOP_KEYS:
        problems.append(f"unexpected or missing top-level keys: {sorted(set(values) ^ TOP_KEYS)}")

    l1, l2 = scene.links.l1, scene.links.l2
    frame_count = max(1, round(duration_s * fps))
    times = [_anchor_ms(kf.at.word, kf.at.occurrence, words) for kf in scene.keyframes]
    poses = [(_to_rad(kf.theta_s_deg), _to_rad(kf.theta_e_deg)) for kf in scene.keyframes]
    shown_s, shown_e = poses[scene.display_keyframe]
    shown_jac = _jacobian(l1, l2, shown_s, shown_e)
    shown_x, shown_y = _tip(l1, l2, shown_s, shown_e)
    expected_display = {
        "j11": shown_jac[0],
        "j12": shown_jac[1],
        "j21": shown_jac[2],
        "j22": shown_jac[3],
        "det": _det(shown_jac),
        "x": shown_x,
        "y": shown_y,
        "theta_s_deg": _to_deg(shown_s),
        "theta_e_deg": _to_deg(shown_e),
        "l1": l1,
        "l2": l2,
    }

    for key, want in (
        ("schema", SCHEMA),
        ("template", TEMPLATE_ID),
        ("topic", scene.topic),
        ("width", WIDTH),
        ("height", HEIGHT),
        ("fps", fps),
        ("frame_count", frame_count),
        ("duration_s", duration_s),
        ("colors", FIELD_COLORS),
        ("links", {"l1": l1, "l2": l2}),
    ):
        if values.get(key) != want:
            problems.append(f"{key} is {values.get(key)!r}, expected {want!r}")

    if not _is_number(values.get("view", {}).get("scale")) or not (
        abs(values["view"]["scale"] - 380 / (l1 + l2)) <= STORAGE_TOL
    ):
        problems.append(f"view.scale is {values.get('view')!r}, expected {380 / (l1 + l2):.9g}")

    display = values.get("display", {})
    if not isinstance(display, dict) or set(display) != set(DISPLAY_PRECISION):
        problems.append(f"display keys must be {sorted(DISPLAY_PRECISION)}")
    else:
        for key, precision in DISPLAY_PRECISION.items():
            value = _shown(display[key], precision)
            if value is None:
                problems.append(f"display.{key} shows {display[key]!r}, not a number with {precision} decimals")
            elif not abs(value - expected_display[key]) <= _display_tolerance(precision):
                problems.append(
                    f"display.{key} shows {display[key]!r}, recomputed {expected_display[key]:.6f} "
                    f"(tolerance ±{_display_tolerance(precision):.4f})"
                )

    frames = _expected_frames(scene, times, poses, fps, frame_count)
    stored_frames = values.get("frames", {})
    if not isinstance(stored_frames, dict) or set(stored_frames) != set(frames):
        problems.append("frames must hold exactly the per-frame series of the model")
    else:
        for field in FRAME_FIELDS:
            _first_mismatch(problems, f"frames.{field}", stored_frames[field], frames[field], STORAGE_TOL)
        _first_mismatch(problems, "frames.singular", stored_frames["singular"], frames["singular"], 0.0)

    readouts = values.get("readouts", [])
    if len(readouts) != len(scene.readouts):
        problems.append(f"readouts has {len(readouts)} rows, scene declares {len(scene.readouts)}")
    for row, spec in zip(readouts, scene.readouts, strict=False):
        field = spec.field
        where = f"readout {spec.label!r} ({field})"
        if row.get("field") != field or row.get("label") != spec.label:
            problems.append(f"{where} is stored as {row!r}")
            continue
        if row.get("color") != FIELD_COLORS[field] or row.get("precision") != READOUT_PRECISION.get(field, 0):
            problems.append(f"{where} has colour or precision {row!r}, expected the declared ones")
        if field in frames and field != "singular":
            precision = READOUT_PRECISION.get(field, 0)
            _first_mismatch(
                problems,
                f"{where} frames.{field}",
                stored_frames.get(field) if isinstance(stored_frames, dict) else None,
                frames[field],
                _display_tolerance(precision),
            )

    plot = values.get("plot", {})
    bound = l1 * l2
    plot_x = [float(v) for v in range(0, 361, PLOT_STEP_DEG)]
    plot_y = [_det(_jacobian(l1, l2, shown_s, _to_rad(v))) for v in plot_x]
    expected_plot_keys = {
        "title",
        "x_label",
        "y_label",
        "x_min",
        "x_max",
        "y_min",
        "y_max",
        "x",
        "y",
        "x_ticks",
        "y_ticks",
    }
    if not isinstance(plot, dict) or set(plot) != expected_plot_keys:
        problems.append(f"plot keys must be {sorted(expected_plot_keys)}")
    else:
        for field in ("title", "x_label", "y_label"):
            want = getattr(scene.plot, field)
            if plot[field] != want:
                problems.append(f"plot.{field} is {plot[field]!r}, expected {want!r}")
        for field, want in (("x_min", 0), ("x_max", 360)):
            if plot[field] != want:
                problems.append(f"plot.{field} is {plot[field]!r}, expected {want!r}")
        for field, want in (("y_min", -bound), ("y_max", bound)):
            if not _is_number(plot[field]) or not abs(plot[field] - want) <= STORAGE_TOL:
                problems.append(f"plot.{field} is {plot[field]!r}, recomputed {want:.9g}")
        _first_mismatch(problems, "plot.x", plot["x"], plot_x, 0.0)
        _first_mismatch(problems, "plot.y", plot["y"], plot_y, STORAGE_TOL)
        expected_x_ticks = [(float(v), str(v)) for v in (0, 90, 180, 270, 360)]
        stored_x = [(tick.get("v"), tick.get("label")) for tick in plot["x_ticks"]]
        if stored_x != expected_x_ticks:
            problems.append(f"plot.x_ticks is {stored_x!r}, expected {expected_x_ticks!r}")
        expected_y_ticks = (-bound, 0.0, bound)
        if len(plot["y_ticks"]) != len(expected_y_ticks):
            problems.append("plot.y_ticks must have three ticks: bottom, zero, top")
        else:
            for tick, want in zip(plot["y_ticks"], expected_y_ticks, strict=True):
                label = _shown(tick.get("label"), 2)
                if not _is_number(tick.get("v")) or not abs(tick["v"] - want) <= STORAGE_TOL:
                    problems.append(f"plot.y_ticks value {tick.get('v')!r}, recomputed {want:.9g}")
                elif label is None or not abs(label - want) <= _display_tolerance(2):
                    problems.append(f"plot.y_ticks label {tick.get('label')!r}, recomputed {want:.6f}")

    typesets = values.get("typesets", [])
    if [ts.get("id") for ts in typesets] != [ts.id for ts in scene.typesets]:
        problems.append("typeset ids do not match the scene")
    else:
        allowed = set(display.values()) if isinstance(display, dict) else set()
        for ts_scene, ts_out in zip(scene.typesets, typesets, strict=True):
            states = ts_out.get("states", [])
            if len(states) != len(ts_scene.steps):
                problems.append(
                    f"typeset {ts_scene.id!r} has {len(states)} states, scene declares {len(ts_scene.steps)}"
                )
                continue
            for number, (step, state) in enumerate(zip(ts_scene.steps, states, strict=True), start=1):
                where = f"typeset {ts_scene.id!r} step {number}"
                latex = state.get("latex")
                if not isinstance(latex, str):
                    problems.append(f"{where} has no latex")
                    continue
                for token in NUMBER.findall(latex):
                    if token not in allowed:
                        problems.append(f"{where} displays {token!r}, which is not a value in values.json")
                try:
                    want_latex = PLACEHOLDER.sub(lambda m: display[m.group(1)], step.latex)
                except KeyError as error:
                    problems.append(f"{where} refers to {error.args[0]!r}, which is not a display value")
                    continue
                if latex != want_latex:
                    problems.append(f"{where} shows {latex!r}, expected {want_latex!r}")
                want_t = _anchor_ms(step.at.word, step.at.occurrence, words)
                if state.get("t_ms") != want_t:
                    problems.append(f"{where} starts at {state.get('t_ms')!r} ms, narration says {want_t}")

    if problems:
        raise NumericVerificationError(name, problems)


def verify_values_file(
    scene: MathExplainerScene,
    words: Sequence[Word],
    path: Path,
    *,
    fps: int,
    duration_s: float,
) -> None:
    """Verify a stored ``values.json`` against the scene it claims to come from."""
    values = json.loads(Path(path).read_text(encoding="utf-8"))
    verify_values(scene, words, values, fps=fps, duration_s=duration_s)
