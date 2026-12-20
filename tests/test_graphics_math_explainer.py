"""Math-explainer template (VS-15-005): model numerics, scene guardrails, and one real Chromium render."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.align import Word
from video_studio.graphics import render as graphics
from video_studio.graphics.math_explainer import (
    MathExplainerScene,
    build_values,
    compile_math_explainer,
)
from video_studio.graphics.math_model import TwoLinkArm, UnreachableError, smoothstep
from video_studio.graphics.render import _inline_vendor

MJS = Path(__file__).resolve().parents[1] / "src/video_studio/graphics/math_model.mjs"
NODE = shutil.which("node")
FFPROBE = shutil.which("ffprobe")

NARRATION = (
    "a planar arm reaches with two links the jacobian maps joint speeds to tip speeds "
    "its determinant measures how much area is scaled then the elbow straightens singular"
).split()


def _words() -> list[Word]:
    return [Word(text, index * 200, index * 200 + 150) for index, text in enumerate(NARRATION)]


def _scene(**overrides) -> MathExplainerScene:
    data = {
        "topic": "Two-link arm: the Jacobian",
        "links": {"l1": 1.0, "l2": 0.8},
        "keyframes": [
            {"at": {"word": "planar"}, "theta_s_deg": 20, "theta_e_deg": 60},
            {"at": {"word": "singular"}, "theta_s_deg": 45, "theta_e_deg": 0},
        ],
        "display_keyframe": 0,
        "typesets": [
            {
                "id": "jacobian",
                "steps": [
                    {
                        "at": {"word": "jacobian"},
                        "latex": r"J = \begin{pmatrix} [[j11]] & \phantom{[[j12]]} \\ "
                        r"\phantom{[[j21]]} & \phantom{[[j22]]} \end{pmatrix}",
                    },
                    {
                        "at": {"word": "maps"},
                        "latex": r"J = \begin{pmatrix} [[j11]] & [[j12]] \\ "
                        r"\phantom{[[j21]]} & \phantom{[[j22]]} \end{pmatrix}",
                    },
                    {
                        "at": {"word": "tip"},
                        "latex": r"J = \begin{pmatrix} [[j11]] & [[j12]] \\ "
                        r"[[j21]] & \phantom{[[j22]]} \end{pmatrix}",
                    },
                    {
                        "at": {"word": "speeds", "occurrence": 2},
                        "latex": r"J = \begin{pmatrix} [[j11]] & [[j12]] \\ "
                        r"[[j21]] & [[j22]] \end{pmatrix}",
                    },
                ],
            },
            {
                "id": "determinant",
                "steps": [
                    {"at": {"word": "determinant"}, "latex": r"\det J = \ell_{s}\,\ell_{e}\,\sin\theta_{e} = [[det]]"}
                ],
            },
        ],
        "readouts": [
            {"field": "theta_e_deg", "label": "elbow angle"},
            {"field": "det", "label": "determinant"},
            {"field": "singular", "label": "state"},
        ],
        "plot": {"title": "det J against elbow angle", "x_label": "elbow angle", "y_label": "det"},
    }
    data.update(overrides)
    return MathExplainerScene.model_validate(data)


# --- model numerics (no browser) -------------------------------------------------------------------------------


def test_forward_kinematics_known_pose():
    arm = TwoLinkArm(1.0, 1.0)
    point = arm.forward(0.0, math.pi / 2)
    assert point.x == pytest.approx(1.0, abs=1e-12) and point.y == pytest.approx(1.0, abs=1e-12)


def test_jacobian_matches_finite_differences():
    arm = TwoLinkArm(1.3, 0.7)
    t1, t2, h = 0.4, 1.1, 1e-6
    jac = arm.jacobian(t1, t2)
    for col, (dt1, dt2) in enumerate([(h, 0.0), (0.0, h)]):
        plus = arm.forward(t1 + dt1, t2 + dt2)
        minus = arm.forward(t1 - dt1, t2 - dt2)
        assert (plus.x - minus.x) / (2 * h) == pytest.approx(jac[0][col], abs=1e-6)
        assert (plus.y - minus.y) / (2 * h) == pytest.approx(jac[1][col], abs=1e-6)


def test_determinant_equals_closed_form():
    arm = TwoLinkArm(1.3, 0.7)
    for t1 in (-2.0, 0.0, 0.9, 3.0):
        for t2 in (-1.5, 0.2, 1.0, 2.9):
            assert arm.determinant(t1, t2) == pytest.approx(arm.closed_form_det(t2), abs=1e-12)


def test_inverse_round_trip_both_elbows():
    arm = TwoLinkArm(1.0, 0.8)
    for elbow in ("up", "down"):
        t1, t2 = arm.inverse(*_pt(arm.forward(0.3, 1.2 if elbow == "up" else -1.2)), elbow=elbow)
        back = arm.forward(t1, t2)
        target = arm.forward(0.3, 1.2 if elbow == "up" else -1.2)
        assert back.x == pytest.approx(target.x, abs=1e-9) and back.y == pytest.approx(target.y, abs=1e-9)
        assert (t2 > 0) == (elbow == "up")


def _pt(p):
    return p.x, p.y


def test_unreachable_target_raises():
    with pytest.raises(UnreachableError):
        TwoLinkArm(1.0, 0.5).inverse(2.0, 0.0)
    with pytest.raises(UnreachableError):
        TwoLinkArm(1.0, 0.5).inverse(0.1, 0.0)


def test_singularities_are_straight_and_folded_elbow():
    arm = TwoLinkArm(1.0, 0.8)
    assert arm.singular_elbows() == (0.0, math.pi)
    assert arm.is_singular(0.0) and arm.is_singular(math.pi)
    assert not arm.is_singular(math.pi / 2)
    for t1 in (0.0, 1.0):
        assert arm.determinant(t1, 0.0) == pytest.approx(0.0, abs=1e-12)


def test_invalid_link_lengths_rejected():
    with pytest.raises(ValueError):
        TwoLinkArm(0.0, 1.0)
    with pytest.raises(ValueError):
        TwoLinkArm(1.0, float("nan"))


def test_smoothstep_is_eased():
    assert smoothstep(0) == 0 and smoothstep(1) == 1 and smoothstep(0.5) == pytest.approx(0.5)
    assert smoothstep(0.1) < 0.1 and smoothstep(0.9) > 0.9


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_javascript_twin_matches_python_model():
    arm = TwoLinkArm(1.0, 0.8)
    grid = [[t1, t2] for t1 in (-2.5, -0.3, 0.0, 1.1, 2.7) for t2 in (-2.0, -0.5, 0.0, 0.9, 3.0)]
    script = (
        f"import * as m from {json.dumps(MJS.as_uri())};"
        "const g = JSON.parse(process.argv[1]); const out = g.map(([a, b]) => ({"
        " p: m.forward(1.0, 0.8, a, b), j: m.jacobian(1.0, 0.8, a, b), d: m.determinant(1.0, 0.8, a, b) }));"
        "console.log(JSON.stringify(out));"
    )
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script, json.dumps(grid)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    js = json.loads(result.stdout)
    for (t1, t2), entry in zip(grid, js, strict=True):
        p = arm.forward(t1, t2)
        assert entry["p"]["x"] == pytest.approx(p.x, abs=1e-12) and entry["p"]["y"] == pytest.approx(p.y, abs=1e-12)
        jac = arm.jacobian(t1, t2)
        for r in range(2):
            for c in range(2):
                assert entry["j"][r][c] == pytest.approx(jac[r][c], abs=1e-12)
        assert entry["d"] == pytest.approx(arm.determinant(t1, t2), abs=1e-12)


# --- builder: values.json is the only source of displayed numbers ---------------------------------------------


def test_scene_rejects_digit_in_topic():
    with pytest.raises(ValidationError, match="numeric character"):
        _scene(topic="The 2-link arm")


def test_scene_rejects_literal_number_in_latex():
    bad = {
        "id": "det",
        "steps": [{"at": {"word": "determinant"}, "latex": r"\det J = 0.69"}],
    }
    with pytest.raises(ValidationError, match="numeric character"):
        _scene(typesets=[bad])


def test_scene_rejects_placeholder_not_in_values():
    bad = {"id": "det", "steps": [{"at": {"word": "determinant"}, "latex": r"\det J = [[det_typo]]"}]}
    with pytest.raises(ValidationError, match="unknown value"):
        _scene(typesets=[bad])


def test_scene_rejects_numeric_readout_label():
    with pytest.raises(ValidationError, match="numeric character"):
        _scene(readouts=[{"field": "det", "label": "determinant x2"}])


def test_values_are_computed_and_written_per_scene(tmp_path):
    spec = compile_math_explainer(_scene(), _words(), out_dir=tmp_path, fps=30, duration_s=6.0)
    values = json.loads((tmp_path / "values.json").read_text())
    assert spec.params == values
    assert spec.template == "math_explainer" and spec.frame_count == 180
    assert values["frame_count"] == 180 and len(values["frames"]["det"]) == 180
    assert values["display"]["j11"] == "-1.13"
    assert values["display"]["det"] == "0.69"


def test_matrix_steps_fill_in_at_narration_words():
    values = build_values(_scene(), _words(), fps=30, duration_s=6.0)
    matrix = next(ts for ts in values["typesets"] if ts["id"] == "jacobian")
    starts = [state["t_ms"] for state in matrix["states"]]
    assert starts == sorted(starts) and len(set(starts)) == 4
    assert starts[0] == NARRATION.index("jacobian") * 200


def test_arm_pose_follows_keyframes_and_eases():
    values = build_values(_scene(), _words(), fps=30, duration_s=6.0)
    frames = values["frames"]
    first_frame = NARRATION.index("planar") * 200 * 30 // 1000
    last_frame = NARRATION.index("singular") * 200 * 30 // 1000
    assert frames["theta_s_deg"][0] == pytest.approx(20)
    assert frames["theta_e_deg"][first_frame - 1] == pytest.approx(60)
    assert frames["theta_e_deg"][last_frame] == pytest.approx(0)
    assert frames["theta_e_deg"][last_frame + 1] == pytest.approx(0)
    # consecutive frames change smoothly: no jumps larger than 5 degrees per frame
    steps = [abs(b - a) for a, b in zip(frames["theta_e_deg"], frames["theta_e_deg"][1:], strict=False)]
    assert max(steps) < 5.0


def test_singular_frames_are_flagged():
    values = build_values(_scene(), _words(), fps=30, duration_s=6.0)
    assert values["frames"]["singular"][0] == 0
    assert sum(values["frames"]["singular"]) >= 1


def test_anchor_missing_from_narration_is_rejected():
    scene = _scene(
        typesets=[{"id": "det", "steps": [{"at": {"word": "eigenvalue"}, "latex": r"\det J"}]}],
    )
    with pytest.raises(ValueError, match="not in the narration"):
        build_values(scene, _words(), fps=30, duration_s=6.0)


def test_keyframes_must_follow_narration_order():
    scene = _scene(
        keyframes=[
            {"at": {"word": "singular"}, "theta_s_deg": 45, "theta_e_deg": 0},
            {"at": {"word": "planar"}, "theta_s_deg": 20, "theta_e_deg": 60},
        ]
    )
    with pytest.raises(ValueError, match="strictly increasing"):
        build_values(scene, _words(), fps=30, duration_s=6.0)


def test_params_stay_within_scene_budget(tmp_path):
    spec = compile_math_explainer(_scene(), _words(), out_dir=tmp_path, fps=30, duration_s=6.0)
    assert len(json.dumps(spec.params).encode()) < 64 * 1024


def test_template_inlines_katex_without_external_references():
    html = _inline_vendor((graphics.TEMPLATE_DIR / "math_explainer.html").read_text(encoding="utf-8"))
    assert 'src="vendor/' not in html and 'href="vendor/' not in html
    assert "url(katex-fonts/" not in html
    assert "data:font/woff2;base64," in html


# --- real Chromium render -------------------------------------------------------------------------------------


@pytest.mark.render
def test_math_explainer_renders_six_second_1080p_mp4(tmp_path):
    if FFPROBE is None or shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg/ffprobe not on PATH")
    ok, reason = graphics.browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    spec = compile_math_explainer(_scene(), _words(), out_dir=tmp_path, fps=30, duration_s=6.0)
    path = tmp_path / "math.mp4"
    result = graphics.render_scene(spec, path, timeout_s=280)
    assert result.frames == 180 and (result.width, result.height) == (1920, 1080)
    probe = subprocess.run(
        [
            FFPROBE,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt,r_frame_rate,nb_read_frames:format=duration",
            "-count_frames",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(probe.stdout)
    stream = data["streams"][0]
    assert stream["codec_name"] == "h264" and stream["pix_fmt"] == "yuv420p"
    assert (int(stream["width"]), int(stream["height"])) == (1920, 1080)
    assert stream["r_frame_rate"] == "30/1"
    assert float(data["format"]["duration"]) == pytest.approx(6.0, abs=0.05)
    assert int(stream["nb_read_frames"]) == 180
