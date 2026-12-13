# Math-explainer template (VS-15-005)

A scene template for the headless renderer (`src/video_studio/graphics`) that explains a two-link planar arm: its
forward kinematics, Jacobian, determinant and singularities. The canvas is black, the topic is a fixed header, each
variable has its own colour, typeset matrices and equations fill in as narration reaches them, readouts are live, and
the plot is computed.

## Guardrail: scenes never type numbers

- `MathExplainerScene` (`src/video_studio/graphics/math_explainer.py`) is the authored scene. It holds model inputs
  (link lengths, keyframe poses in degrees), word anchors into the narration, LaTeX steps and readout labels.
- Authored text may not contain any numeric character (Unicode categories Nd, No, Nl). A digit in a topic, label, plot
  title or LaTeX is a build-time error.
- Numbers on screen are written as `[[key]]` placeholders. A key must be one of the computed display keys (`j11`, `j12`,
  `j21`, `j22`, `det`, `x`, `y`, `theta_s_deg`, `theta_e_deg`, `l1`, `l2`). Unknown keys are rejected.
- The builder runs `math_model.py` over the timeline and writes `values.json` in the scene's output directory. The
  template receives that document as its only input and draws from it. Formatting uses the declared precision.

## Numeric verifier (VS-15-006)

`src/video_studio/graphics/math_verify.py` is a second implementation that recomputes every value the scene shows and
compares it with `values.json`. It does not import `math_model` and shares none of its arithmetic:

- Forward kinematics is written with complex exponentials. The Jacobian is a central finite difference of that forward
  map. Angles convert with an explicit `pi / 180`. Anchors use their own normalisation. Pose easing is `3s^2 - 2s^3`.
- `compile_math_explainer` runs `verify_values` on the `values.json` it has just written and read back, before any
  `SceneSpec` is returned. A scene whose values do not verify is rejected at build time with
  `NumericVerificationError`, which names the scene (its topic) and each value that fails.
- Tolerance for an on-screen value is half a unit in its declared precision (plus float noise). For example `det` at
  2 decimals passes within ±0.005. Stored series that are drawn but not printed (arm frames, plot points) pass within
  `1e-6`, the storage rounding.
- Structure is checked too: unknown top-level keys are rejected, so an extra key cannot hide a number. The digit guard
  is re-run on the scene's own fields, so a scene built past pydantic validation still fails. Every number that appears
  in a LaTeX string must be one of the display values, and must match the authored LaTeX with its placeholders filled.
- `verify_values_file(scene, words, path, fps=..., duration_s=...)` checks a `values.json` already on disk, for jobs
  that load a stored document.

What the verifier does not cover: the browser template's own text. The template shows only what `values.json` holds
(LaTeX strings, tick labels, readouts formatted from `frames`), and the tests check that the data it is given is right.
A template change that prints a literal number would not be caught by this verifier.

## Model library

- `src/video_studio/graphics/math_model.py` (Python): `TwoLinkArm` with `forward`, `jacobian`, `determinant`,
  `closed_form_det`, `inverse` (elbow up or down), `is_singular`, `singular_elbows`, `reach`.
- `src/video_studio/graphics/math_model.mjs` (JavaScript twin): `forward`, `jacobian`, `determinant`, `inverse`,
  `isSingular`. It is not used at render time. The tests check it against the Python model.

## Timeline

- Anchors resolve to the start time of a word in the narration (`align.Word`), with an optional occurrence number.
- Keyframes must appear in strictly increasing narration order. Between keyframes the pose eases with a smoothstep
  curve, so there are no velocity jumps and no hard cuts. Typeset steps crossfade over 350 ms.
- Frames depend only on the frame index: `t = index / fps`. Rendering is deterministic.

## Layout (1920x1080)

- Top: topic header and rule.
- Left: arm drawing with an end-effector trail, and the det(J)-against-elbow-angle plot with a playhead.
- Right: up to two typeset blocks, then a live readout table (elbow angle, determinant, singular or regular).

## Limits

- Duration 0 to 20 s, `fps` 1 to 60 (the scene's `values.json` must fit the 64 KB parameter budget).
- Up to 12 keyframes, 2 typeset blocks of up to 8 steps each, 6 readouts.

## Example

```python
from video_studio.align import Word
from video_studio.graphics.math_explainer import MathExplainerScene, compile_math_explainer
from video_studio.graphics.render import render_scene

scene = MathExplainerScene.model_validate({
    "topic": "Two-link arm: the Jacobian",
    "links": {"l1": 1.0, "l2": 0.8},
    "keyframes": [
        {"at": {"word": "planar"}, "theta_s_deg": 20, "theta_e_deg": 60},
        {"at": {"word": "singular"}, "theta_s_deg": 45, "theta_e_deg": 0},
    ],
    "typesets": [{"id": "det", "steps": [
        {"at": {"word": "determinant"}, "latex": r"\det J = \ell_{s}\,\ell_{e}\,\sin\theta_{e} = [[det]]"},
    ]}],
    "readouts": [{"field": "det", "label": "determinant"}],
    "plot": {"title": "det J against elbow angle", "x_label": "elbow angle", "y_label": "det"},
})
spec = compile_math_explainer(scene, words, out_dir=out_dir, fps=30, duration_s=6.0)
render_scene(spec, out_dir / "math.mp4")
```

`words` is the list of `align.Word` from the narration. The output is H.264 `yuv420p` MP4 at 1920x1080.

## Not in this slice

- No CLI or HTTP entry point yet. The scene is built from Python (`compile_math_explainer`).
- No narration audio or captions: the renderer produces video only. Those come from the timeline composer.
- Fonts: see the open item in `docs/P0_LICENSE_AUDIT.md`.
