"""Numeric verifier for math-explainer scenes (VS-15-006): recomputation, build-time rejection, negatives."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest

from video_studio.align import Word
from video_studio.graphics import math_explainer as explainer
from video_studio.graphics import math_verify
from video_studio.graphics.math_explainer import (
    MathExplainerScene,
    build_values,
    compile_math_explainer,
)
from video_studio.graphics.math_model import TwoLinkArm
from video_studio.graphics.math_verify import NumericVerificationError, verify_values, verify_values_file

NARRATION = (
    "a planar arm reaches with two links the jacobian maps joint speeds to tip speeds "
    "its determinant measures how much area is scaled then the elbow straightens singular"
).split()
TOPIC = "Two-link arm: the Jacobian"


def _words() -> list[Word]:
    return [Word(text, index * 200, index * 200 + 150) for index, text in enumerate(NARRATION)]


def _scene() -> MathExplainerScene:
    return MathExplainerScene.model_validate(
        {
            "topic": TOPIC,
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
                            "latex": r"J = \begin{pmatrix} [[j11]] & [[j12]] \\ [[j21]] & [[j22]] \end{pmatrix}",
                        },
                    ],
                },
                {
                    "id": "determinant",
                    "steps": [
                        {
                            "at": {"word": "determinant"},
                            "latex": r"\det J = \ell_{s}\,\ell_{e}\,\sin\theta_{e} = [[det]]",
                        }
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
    )


def _values() -> dict:
    return build_values(_scene(), _words(), fps=30, duration_s=6.0)


def _verify(values: dict) -> None:
    verify_values(_scene(), _words(), values, fps=30, duration_s=6.0)


def test_clean_values_verify():
    _verify(_values())


def test_verifier_is_a_separate_code_path_from_the_model():
    tree = ast.parse(Path(math_verify.__file__).read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert "video_studio.graphics.math_model" not in imported
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "build_values" not in names and "TwoLinkArm" not in names


def test_second_implementation_agrees_with_the_model_on_the_display_values():
    arm = TwoLinkArm(1.0, 0.8)
    values = _values()
    shown_s, shown_e = (0.3490658503988659, 1.0471975511965976)
    jac = arm.jacobian(shown_s, shown_e)
    assert float(values["display"]["j11"]) == pytest.approx(jac[0][0], abs=0.005)
    assert float(values["display"]["det"]) == pytest.approx(arm.determinant(shown_s, shown_e), abs=0.005)
    assert float(values["display"]["det"]) == pytest.approx(0.8 * 0.8660254037844386, abs=0.005)


def test_tampered_display_value_fails_and_names_scene_and_value():
    values = _values()
    values["display"]["det"] = "0.70"
    with pytest.raises(NumericVerificationError) as info:
        _verify(values)
    assert info.value.scene == TOPIC
    assert any("display.det" in message and "0.70" in message for message in info.value.mismatches)
    assert TOPIC in str(info.value)


def test_tampered_frame_series_fails_and_names_the_frame():
    values = _values()
    values["frames"]["x"][10] += 0.01
    with pytest.raises(NumericVerificationError, match=r"frames\.x\[10\]"):
        _verify(values)


def test_tampered_plot_series_fails():
    values = _values()
    values["plot"]["y"][45] += 0.02
    with pytest.raises(NumericVerificationError, match=r"plot\.y\[45\]"):
        _verify(values)


def test_tampered_readout_frames_fail():
    values = _values()
    values["frames"]["det"][3] = 0.0
    with pytest.raises(NumericVerificationError, match=r"frames\.det\[3\]"):
        _verify(values)


def test_tampered_typeset_latex_with_a_typed_number_fails():
    values = _values()
    values["typesets"][1]["states"][0]["latex"] = r"\det J = \ell_{s}\,\ell_{e}\,\sin\theta_{e} = 0.70"
    with pytest.raises(NumericVerificationError, match=r"displays '0\.70', which is not a value in values\.json"):
        _verify(values)


def test_tampered_typeset_start_time_fails():
    values = _values()
    values["typesets"][0]["states"][0]["t_ms"] += 1
    with pytest.raises(NumericVerificationError, match="starts at"):
        _verify(values)


def test_extra_key_in_values_is_rejected():
    values = _values()
    values["note"] = 3.14159
    with pytest.raises(NumericVerificationError, match="unexpected or missing top-level keys"):
        _verify(values)


def test_wrong_precision_on_screen_fails():
    values = _values()
    values["display"]["x"] = "0.7"
    with pytest.raises(NumericVerificationError, match="display.x shows '0.7'"):
        _verify(values)


def test_tampered_values_file_on_disk_fails(tmp_path):
    compile_math_explainer(_scene(), _words(), out_dir=tmp_path, fps=30, duration_s=6.0)
    path = tmp_path / "values.json"
    verify_values_file(_scene(), _words(), path, fps=30, duration_s=6.0)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["display"]["j22"] = "0.10"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(NumericVerificationError, match="display.j22"):
        verify_values_file(_scene(), _words(), path, fps=30, duration_s=6.0)


def test_mistyped_literal_in_scene_bypassing_validation_is_rejected_at_build(tmp_path):
    scene = _scene()
    bad_step = explainer.TypesetStep.model_construct(at=explainer.Anchor(word="determinant"), latex=r"\det J = 0.69")
    bad_typeset = explainer.Typeset.model_construct(id="determinant", steps=(bad_step,))
    scene = scene.model_copy(update={"typesets": (scene.typesets[0], bad_typeset)})
    with pytest.raises(NumericVerificationError, match="numeric character") as info:
        compile_math_explainer(scene, _words(), out_dir=tmp_path, fps=30, duration_s=6.0)
    assert info.value.scene == TOPIC


def test_mistyped_literal_is_still_rejected_by_scene_validation():
    with pytest.raises(ValueError, match="numeric character"):
        MathExplainerScene.model_validate({**_scene().model_dump(), "topic": "Two-link arm: 2 links"})


def test_build_rejects_values_that_fail_verification(tmp_path, monkeypatch):
    real_build = explainer.build_values

    def tampered_build(*args, **kwargs):
        doc = real_build(*args, **kwargs)
        doc["display"]["det"] = "0.70"
        return doc

    monkeypatch.setattr(explainer, "build_values", tampered_build)
    with pytest.raises(NumericVerificationError, match="display.det"):
        compile_math_explainer(_scene(), _words(), out_dir=tmp_path, fps=30, duration_s=6.0)


def test_build_succeeds_and_returns_spec_for_clean_scene(tmp_path):
    spec = compile_math_explainer(_scene(), _words(), out_dir=tmp_path, fps=30, duration_s=6.0)
    assert spec.params == json.loads((tmp_path / "values.json").read_text(encoding="utf-8"))


def test_verifier_rejects_wrong_fps_claim():
    with pytest.raises(NumericVerificationError, match="frame_count"):
        verify_values(_scene(), _words(), copy.deepcopy(_values()), fps=24, duration_s=6.0)


def test_stored_series_within_storage_tolerance_pass():
    values = _values()
    values["frames"]["x"][7] += 4e-7
    _verify(values)
