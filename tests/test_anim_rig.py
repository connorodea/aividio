"""Rig manifest model, the rig checker and the three spike rigs (VS-14-002).

The render tests need Chromium from the Playwright package in web/ (pnpm install there). They skip with a reason
only when that Chromium cannot launch, as tests/test_graphics_render.py does.
"""

from __future__ import annotations

import copy
import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from video_studio.anim.rig import (
    REQUIRED_MOUTHS,
    RIGS_DIR,
    RigEyes,
    RigFile,
    RigManifest,
    RigMouths,
    RigPart,
    RigRights,
    SvgParseError,
    check_rig,
    load_rig,
    parse_svg_ids,
    rig_ids,
    sha256_file,
)
from video_studio.anim.sheet import (
    BACKGROUND,
    SHEET_POSES,
    Pose,
    clamp_pose,
    idle_html,
    idle_poses,
    pose_sheet_html,
    render_idle,
    render_pose_sheet,
)
from video_studio.graphics.render import browser_status
from video_studio.graphics.scene import MAX_HTML_CHARS, SceneSpec

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "docs" / "animation-studio" / "pipeline" / "contracts.schema.json"
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")
SPIKE_RIGS = ("bobbin", "stilt", "tuff")
ZERO_SHA = "0" * 64

GOOD_SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="10 20 200 300">
  <!-- <g id="only_in_a_comment"/> -->
  <g id="leg"><rect width="10" height="40"/></g>
  <g id="body">
    <g id="arm"><g id="forearm"><circle r="4"/></g></g>
    <g id="head">
      <g id="eyes_open"><g id="pupils"><circle r="2"/></g></g>
      <g id="eyes_closed"/>
      <g id="mouth_A"/><g id="mouth_B"/><g id="mouth_C"/><g id="mouth_D"/>
      <g id="mouth_E"/><g id="mouth_F"/><g id="mouth_X"/>
    </g>
  </g>
</svg>
"""


def _good() -> dict:
    return {
        "character_id": "tester",
        "version": 1,
        "svg": {"path": "character.svg", "sha256": ZERO_SHA},
        "view_box": [10, 20, 200, 300],
        "parts": [
            {"id": "body", "parent": None, "pivot": [110, 200], "rotate_deg": [-10, 10]},
            {"id": "head", "parent": "body", "pivot": [110, 120], "rotate_deg": [-20, 20]},
            {"id": "arm", "parent": "body", "pivot": [80, 140], "rotate_deg": [-40, 170]},
            {"id": "forearm", "parent": "arm", "pivot": [70, 180], "rotate_deg": [-20, 140]},
            {"id": "leg", "parent": None, "pivot": [100, 260], "rotate_deg": [-20, 35]},
        ],
        "mouths": {shape: f"mouth_{shape}" for shape in REQUIRED_MOUTHS},
        "eyes": {"open": "eyes_open", "closed": "eyes_closed", "pupils": "pupils"},
        "pose_sheet": {"path": "pose_sheet.png", "sha256": ZERO_SHA},
        "rights": {"basis": "original", "record_id": "rec-1", "human_checked": False},
    }


def _manifest(**changes) -> RigManifest:
    return RigManifest.model_validate(_good() | changes)


@pytest.fixture(scope="module")
def schema() -> dict:
    return json.loads(CONTRACTS.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def validator(schema: dict) -> Draft202012Validator:
    return Draft202012Validator({"$ref": "#/$defs/rig_manifest", "$defs": schema["$defs"]})


@pytest.fixture(scope="module")
def chromium():
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")


# --- the models mirror the contract ---------------------------------------------------------------------------


def test_models_name_the_same_fields_as_the_contract(schema: dict) -> None:
    defs = schema["$defs"]
    rig = defs["rig_manifest"]
    pairs = [
        (RigManifest, rig),
        (RigPart, rig["properties"]["parts"]["items"]),
        (RigMouths, rig["properties"]["mouths"]),
        (RigEyes, rig["properties"]["eyes"]),
        (RigFile, defs["file"]),
        (RigRights, defs["rights"]),
    ]
    for model, node in pairs:
        assert set(model.model_fields) == set(node["properties"]), model.__name__
        required = {name for name, field in model.model_fields.items() if field.is_required()}
        assert required == set(node["required"]), model.__name__
        assert node["additionalProperties"] is False and model.model_config["extra"] == "forbid"


def test_a_good_manifest_passes_the_model_and_the_contract(validator: Draft202012Validator) -> None:
    manifest = RigManifest.model_validate(_good())
    assert list(validator.iter_errors(_good())) == []
    assert list(validator.iter_errors(manifest.to_contract())) == []
    assert manifest.to_contract() == _good()


def test_optional_ids_are_left_out_of_the_contract_form(validator: Draft202012Validator) -> None:
    doc = _good()
    del doc["eyes"]["pupils"]
    out = RigManifest.model_validate(doc).to_contract()
    assert out == doc and "G" not in out["mouths"]
    assert list(validator.iter_errors(out)) == []


def _without(doc: dict, *path: str) -> dict:
    node = doc
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return doc


def _with(doc: dict, value: object, *path: str | int) -> dict:
    node = doc
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return doc


BAD_MANIFESTS = {
    "unknown top-level field": lambda d: _with(d, 1, "extra"),
    "missing rights": lambda d: _without(d, "rights"),
    "missing mouth X": lambda d: _without(d, "mouths", "X"),
    "unknown mouth shape": lambda d: _with(d, "mouth_Z", "mouths", "Z"),
    "missing closed eyes": lambda d: _without(d, "eyes", "closed"),
    "character id with a capital": lambda d: _with(d, "Tester", "character_id"),
    "version zero": lambda d: _with(d, 0, "version"),
    "two parts only": lambda d: _with(d, d["parts"][:2], "parts"),
    "part id with a space": lambda d: _with(d, "left arm", "parts", 2, "id"),
    "pivot with three numbers": lambda d: _with(d, [1, 2, 3], "parts", 0, "pivot"),
    "part without rotate_deg": lambda d: _without(d, "parts", 0, "rotate_deg"),
    "view box with three numbers": lambda d: _with(d, [0, 0, 10], "view_box"),
    "sha256 that is not hex": lambda d: _with(d, "z" * 64, "svg", "sha256"),
    "rights basis not in the list": lambda d: _with(d, "fair_use", "rights", "basis"),
    "rights record id too short": lambda d: _with(d, "ab", "rights", "record_id"),
}


@pytest.mark.parametrize("name", sorted(BAD_MANIFESTS))
def test_a_bad_manifest_fails_the_model_and_the_contract(name: str, validator: Draft202012Validator) -> None:
    doc = BAD_MANIFESTS[name](copy.deepcopy(_good()))
    assert list(validator.iter_errors(doc)) != [], "the contract accepted it"
    with pytest.raises(ValidationError):
        RigManifest.model_validate(doc)


# --- check_rig ------------------------------------------------------------------------------------------------


def test_a_whole_rig_has_no_problems() -> None:
    assert check_rig(_manifest(), GOOD_SVG) == []


def test_svg_ids_know_their_ancestors_and_skip_comments() -> None:
    ids = parse_svg_ids(GOOD_SVG)
    assert ids["forearm"] == ("arm", "body")
    assert ids["leg"] == ()
    assert "only_in_a_comment" not in ids


def test_every_missing_id_is_reported_in_one_pass() -> None:
    svg = GOOD_SVG
    for gone in ('<g id="mouth_D"/>', '<g id="eyes_closed"/>'):
        assert gone in svg
        svg = svg.replace(gone, "")
    svg = svg.replace('id="forearm"', 'id="lower_arm"').replace('id="pupils"', 'id="dots"')
    assert check_rig(_manifest(), svg) == [
        "part forearm: no element with this id in the SVG",
        "mouth D: no element with id mouth_D in the SVG",
        "eyes closed: no element with id eyes_closed in the SVG",
        "eyes pupils: no element with id pupils in the SVG",
    ]


def test_optional_mouth_shapes_are_checked_only_when_named() -> None:
    doc = _good()
    doc["mouths"]["G"] = "mouth_G"
    assert check_rig(RigManifest.model_validate(doc), GOOD_SVG) == ["mouth G: no element with id mouth_G in the SVG"]
    del doc["eyes"]["pupils"]
    del doc["mouths"]["G"]
    assert check_rig(RigManifest.model_validate(doc), GOOD_SVG.replace('id="pupils"', "")) == []


def test_a_parent_that_is_not_a_part_is_reported() -> None:
    doc = _good()
    doc["parts"][1]["parent"] = "torso"
    doc["parts"][4]["parent"] = "leg"
    assert check_rig(RigManifest.model_validate(doc), GOOD_SVG) == [
        "part head: parent torso is not a part",
        "part leg: is its own parent",
    ]


def test_a_part_drawn_outside_its_parent_is_reported() -> None:
    doc = _good()
    doc["parts"][4]["parent"] = "body"
    assert check_rig(RigManifest.model_validate(doc), GOOD_SVG) == [
        "part leg: its SVG element is not inside the element of its parent body"
    ]


def test_a_pivot_outside_the_view_box_is_reported_with_a_shifted_origin() -> None:
    doc = _good()
    # The view box starts at (10, 20) and ends at (210, 320): (5, 200) is left of it, (110, 321) is below it.
    doc["parts"][0]["pivot"] = [5, 200]
    doc["parts"][1]["pivot"] = [110, 321]
    doc["parts"][2]["pivot"] = [10, 20]
    doc["parts"][3]["pivot"] = [210, 320]
    assert check_rig(RigManifest.model_validate(doc), GOOD_SVG) == [
        "part body: pivot (5, 200) is outside the view box",
        "part head: pivot (110, 321) is outside the view box",
    ]


def test_a_view_box_that_differs_from_the_svg_is_reported() -> None:
    assert check_rig(_manifest(view_box=[0, 20, 220, 300]), GOOD_SVG) == [
        "view_box 0 20 220 300 differs from the SVG viewBox 10 20 200 300"
    ]
    assert check_rig(_manifest(), GOOD_SVG.replace("10 20 200 300", "10,20,200,300")) == []
    assert check_rig(_manifest(), GOOD_SVG.replace(' viewBox="10 20 200 300"', "")) == [
        "the SVG root has no viewBox with four numbers"
    ]


def test_duplicate_parts_swapped_limits_and_an_empty_view_box_are_reported() -> None:
    doc = _good()
    doc["parts"].append(copy.deepcopy(doc["parts"][4]))
    doc["parts"][0]["rotate_deg"] = [10, -10]
    doc["view_box"] = [10, 20, 0, 300]
    found = check_rig(RigManifest.model_validate(doc), GOOD_SVG)
    assert "part id leg is used twice" in found
    assert "part body: rotate_deg minimum 10 is above maximum -10" in found
    assert "view_box width and height must be above zero, got 0 x 300" in found


def test_broken_or_unsafe_svg_is_one_clear_problem() -> None:
    assert check_rig(_manifest(), "<svg><g id='body'>")[0].startswith("the SVG is not well-formed XML")
    unsafe = '<!DOCTYPE svg [<!ENTITY x "y">]>' + GOOD_SVG.split("?>", 1)[1]
    assert check_rig(_manifest(), unsafe) == ["the SVG declares a DOCTYPE or an entity, which a rig may not use"]
    with pytest.raises(SvgParseError):
        parse_svg_ids(unsafe)


def test_load_rig_refuses_a_broken_rig(tmp_path: Path) -> None:
    (tmp_path / "rig.json").write_text(json.dumps(_good()), encoding="utf-8")
    (tmp_path / "character.svg").write_text(GOOD_SVG.replace('<g id="mouth_X"/>', ""), encoding="utf-8")
    with pytest.raises(ValueError, match="mouth X: no element with id mouth_X"):
        load_rig(tmp_path)


# --- the three spike rigs -------------------------------------------------------------------------------------


def test_the_spike_ships_three_rigs() -> None:
    assert tuple(rig_ids()) == SPIKE_RIGS


def _png_size(path: Path) -> tuple[int, int]:
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR"
    return struct.unpack(">II", head[16:24])


@pytest.mark.parametrize("rig_id", SPIKE_RIGS)
def test_spike_rig_passes_the_contract_and_the_checker(rig_id: str, validator: Draft202012Validator) -> None:
    rig_dir = RIGS_DIR / rig_id
    raw = json.loads((rig_dir / "rig.json").read_text(encoding="utf-8"))
    assert list(validator.iter_errors(raw)) == []
    manifest, svg_text = load_rig(rig_dir)
    assert check_rig(manifest, svg_text) == []
    assert manifest.to_contract() == raw
    assert manifest.character_id == rig_id
    assert {"body", "head", "arm_l", "arm_r", "leg_l", "leg_r"} <= {p.id for p in manifest.parts}
    assert manifest.rights.basis == "original"
    # No person has signed these off yet. Only a human reviewer may set this to true.
    assert manifest.rights.human_checked is False
    # The manifest names exact files: a changed SVG or sheet must come with a rebuilt manifest.
    assert sha256_file(rig_dir / manifest.svg.path) == manifest.svg.sha256
    assert sha256_file(rig_dir / manifest.pose_sheet.path) == manifest.pose_sheet.sha256
    assert _png_size(rig_dir / manifest.pose_sheet.path) == (1920, 1080)


@pytest.mark.parametrize("rig_id", SPIKE_RIGS)
def test_spike_rig_svg_is_self_contained(rig_id: str) -> None:
    svg_text = (RIGS_DIR / rig_id / "character.svg").read_text(encoding="utf-8")
    # One page holds several copies of a rig; an id reference would resolve to the first copy only.
    for banned in ("url(#", "href=", "<script", "<image", "<style", "<foreignObject"):
        assert banned not in svg_text, banned


def test_spike_rigs_have_different_silhouettes() -> None:
    ratios = sorted(m.view_box[2] / m.view_box[3] for m, _ in (load_rig(RIGS_DIR / r) for r in SPIKE_RIGS))
    assert all(b - a > 0.1 for a, b in zip(ratios, ratios[1:], strict=False)), ratios


# --- poses ----------------------------------------------------------------------------------------------------


def test_the_sheet_has_the_six_poses() -> None:
    assert [label for label, _ in SHEET_POSES] == [
        "neutral",
        "talk (mouth D)",
        "blink",
        "arm raised",
        "walk step",
        "surprised",
    ]
    by_label = dict(SHEET_POSES)
    assert by_label["neutral"] == Pose()
    assert by_label["talk (mouth D)"].mouth == "D"
    assert by_label["blink"].eyes == "closed"


@pytest.mark.parametrize("rig_id", SPIKE_RIGS)
def test_sheet_and_idle_poses_stay_inside_the_rig_limits(rig_id: str) -> None:
    manifest, _ = load_rig(RIGS_DIR / rig_id)
    for pose in [pose for _, pose in SHEET_POSES] + idle_poses(30, 3.0):
        assert clamp_pose(manifest, pose) == pose


def test_clamp_holds_rotation_and_drops_unknown_parts() -> None:
    manifest = _manifest()
    pose = Pose(rotate={"head": 90, "arm": -500, "tail": 30}, translate={"tail": (1, 2), "leg": (0, -4)}, mouth="H")
    held = clamp_pose(manifest, pose)
    assert held.rotate == {"head": 20, "arm": -40}
    assert held.translate == {"leg": (0, -4)}
    assert held.mouth == "X"


def test_idle_is_three_seconds_with_blinks_and_every_mouth_shape() -> None:
    poses = idle_poses(30, 3.0)
    assert len(poses) == 90
    assert {p.mouth for p in poses} == set(REQUIRED_MOUTHS)
    assert 4 <= sum(p.eyes == "closed" for p in poses) <= 12
    assert poses[0].eyes == "open" and poses[-1].mouth == "X"
    assert len({p.translate["body"] for p in poses}) > 10
    assert idle_poses(30, 3.0) == poses


def test_scenes_fit_the_renderer_and_refuse_a_broken_rig() -> None:
    manifest, svg_text = load_rig(RIGS_DIR / "bobbin")
    sheet = pose_sheet_html(manifest, svg_text)
    assert sheet.count('class="rig-cell"') == 6
    assert len(sheet) < MAX_HTML_CHARS and len(idle_html(manifest, svg_text, fps=30, duration_s=3.0)) < MAX_HTML_CHARS
    assert pose_sheet_html(manifest, svg_text) == sheet
    SceneSpec(html=sheet, width=1920, height=1080, fps=1, duration_s=1)
    with pytest.raises(ValueError, match="part head: no element with this id"):
        pose_sheet_html(manifest, svg_text.replace('id="head"', 'id="noggin"'))


# --- real renders ---------------------------------------------------------------------------------------------


def _rgb(path: Path, width: int, height: int, frame: int = 0) -> bytes:
    raw = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(path), "-vf", f"select='eq(n,{frame})'", "-frames:v", "1"]
        + ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    ).stdout
    assert len(raw) == width * height * 3
    return raw


def _drawn_share(raw: bytes) -> float:
    """Share of pixels that are clearly not the plain background."""
    back = tuple(int(BACKGROUND[i : i + 2], 16) for i in (1, 3, 5))
    drawn = sum(1 for i in range(0, len(raw), 3) if max(abs(raw[i + c] - back[c]) for c in range(3)) > 40)
    return drawn / (len(raw) // 3)


@pytest.mark.render
@needs_ffmpeg
def test_pose_sheet_frame_is_not_blank(tmp_path: Path, chromium) -> None:
    manifest, svg_text = load_rig(RIGS_DIR / "tuff")
    out = render_pose_sheet(manifest, svg_text, tmp_path / "sheet.png", width=640, height=360)
    assert _png_size(out) == (640, 360)
    raw = _rgb(out, 640, 360)
    assert _drawn_share(raw) > 0.04, "pose sheet is blank: no character was drawn"
    # Six characters stand side by side: every sixth of the width has ink in it.
    for cell in range(6):
        left = 19 + cell * 100.3  # 3vw page padding, then six equal cells
        columns = range(int(left) + 10, int(left + 100.3) - 10)
        strip = b"".join(raw[(y * 640 + x) * 3 : (y * 640 + x) * 3 + 3] for y in range(60, 300, 2) for x in columns)
        assert _drawn_share(strip) > 0.04, f"cell {cell} is empty"


@pytest.mark.render
@needs_ffmpeg
def test_idle_clip_moves_blinks_and_talks(tmp_path: Path, chromium) -> None:
    manifest, svg_text = load_rig(RIGS_DIR / "bobbin")
    result = render_idle(manifest, svg_text, tmp_path / "idle.mp4", width=480, height=270, fps=8, duration_s=1.5)
    assert result.frames == 12
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0"]
        + ["-show_entries", "stream=codec_name,width,height,nb_read_frames", "-of", "json", str(result.path)],
        capture_output=True,
        text=True,
        check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("h264", 480, 270)
    assert abs(int(stream["nb_read_frames"]) - 12) <= 1
    rest, wide_mouth, blink = (_rgb(result.path, 480, 270, n) for n in (0, 5, 9))
    assert _drawn_share(rest) > 0.04

    def changed(a: bytes, b: bytes) -> int:
        return sum(1 for i in range(0, len(a), 3) if abs(a[i] - b[i]) > 60)

    # Frame 5 (0.625 s) shows mouth D; frame 9 (1.125 s) is inside the first blink.
    assert changed(rest, wide_mouth) > 100
    assert changed(rest, blink) > 300
