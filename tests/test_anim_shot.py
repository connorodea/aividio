"""Rig runtime: one shot as one HTML scene, six pose primitives and mouth shapes (VS-14-003).

Three kinds of test. Plan tests are pure Python. Pose tests run the maths half of ``shot_scene.js`` under plain
``node`` (no browser, no DOM); they skip only when node is missing. Render tests need Chromium from the Playwright
package in web/ and skip with a reason only when it cannot launch, as tests/test_graphics_render.py does.
"""

from __future__ import annotations

import base64
import copy
import json
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from typing import Any

import pytest

from video_studio.anim import shot as shot_mod
from video_studio.anim.rig import RIGS_DIR, load_rig
from video_studio.anim.shot import (
    LATER_PRIMITIVES,
    SCENE_JS,
    SUPPORTED_PRIMITIVES,
    Shot,
    ShotError,
    blink_closed_window,
    build_shot_plan,
    demo_shot,
    local_window,
    render_shot,
    shot_frame_limit,
    shot_html,
    stage_layout,
    walk_steps,
)
from video_studio.graphics.render import GraphicsRenderError, browser_status
from video_studio.graphics.scene import MAX_HTML_CHARS

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
NODE = shutil.which("node")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")
CAST = ("bobbin", "stilt", "tuff")
CANVAS = (480, 270)
FILL = "#dfe9ef"


@pytest.fixture(scope="module")
def rigs() -> dict:
    return {name: load_rig(RIGS_DIR / name) for name in CAST}


@pytest.fixture(scope="module")
def chromium():
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")


def _act(actor: str, primitive: str, start: int, frames: int, **params: Any) -> dict:
    return {
        "actor_id": actor,
        "primitive": primitive,
        "start_frame": start,
        "duration_frames": frames,
        "params": params,
    }


def _line(line_id: str, speaker: str, start: int, frames: int) -> dict:
    timed = {"line_id": line_id, "speaker_id": speaker, "text": "Words.", "start_frame": start}
    return timed | {"duration_frames": frames, "emotion": "neutral", "audio_ref": None}


def _shot(actions: list[dict], *, dialogue: list[dict] | None = None, cast=CAST, frames: int = 48, start: int = 0):
    return {
        "shot_id": "shot_t",
        "start_frame": start,
        "duration_frames": frames,
        "background_asset_id": "bg_t",
        "camera": {"shot_type": "wide", "zoom_start": 1.0, "zoom_end": 1.0},
        "characters_present": list(cast),
        "actions": actions,
        "dialogue": dialogue or [],
        "sounds": [],
        "story_purpose": "A test shot",
    }


def _timing(line_id: str, start: int, frames: int, visemes: list[tuple[int, str]], fps: int = 12) -> dict:
    cues = [{"frame": f, "shape": s} for f, s in visemes]
    return {
        "fps": fps,
        "lines": [{"line_id": line_id, "start_frame": start, "duration_frames": frames, "words": [], "visemes": cues}],
    }


# --- frame ranges and other whole-number maths ----------------------------------------------------------------


def test_episode_frames_become_shot_frames() -> None:
    shot = Shot.model_validate(_shot([], frames=48, start=300))
    assert local_window(shot, 300, 48, "x") == (0, 48)
    assert local_window(shot, 310, 12, "x") == (10, 22)
    for start, frames in ((299, 5), (340, 9), (348, 1)):
        with pytest.raises(ShotError, match="outside the shot"):
            local_window(shot, start, frames, "action 1")


def test_a_blink_closes_the_eyes_for_about_an_eighth_of_a_second_in_the_middle() -> None:
    assert blink_closed_window(0, 8, 24) == (2, 5)
    assert blink_closed_window(100, 120, 30) == (108, 112)
    assert blink_closed_window(5, 6, 24) == (5, 6)  # a one-frame blink is all closed
    assert blink_closed_window(0, 9, 12) == (3, 5)  # never under two frames when there is room
    for start, end, fps in ((0, 8, 24), (3, 50, 60), (7, 9, 25)):
        first, last = blink_closed_window(start, end, fps)
        assert start <= first < last <= end


def test_walk_steps_are_whole_and_follow_distance_then_time() -> None:
    assert walk_steps(600, 250, 66, 24) == 8  # 600 px in strides of 75 px
    assert walk_steps(6000, 250, 24, 24) == 4  # capped: at most one step per quarter second
    assert walk_steps(10, 250, 48, 24) == 2  # never under two
    assert walk_steps(0, 250, 48, 24) == 4  # on the spot: two steps a second


def test_the_frame_limit_is_whole_frames() -> None:
    assert shot_frame_limit(24) == 2880
    assert shot_frame_limit(30) == 3600


def test_rigs_stand_left_to_right_on_one_ground_line_at_one_scale(rigs: dict) -> None:
    boxes = stage_layout([tuple(rigs[c][0].view_box) for c in CAST], (1920, 1080))
    assert [b["home_x"] for b in boxes] == [480.0, 960.0, 1440.0]
    assert {round(b["top"] + b["height"], 1) for b in boxes} == {972.0}
    scales = {round(b["width"] / rigs[c][0].view_box[2], 4) for b, c in zip(boxes, CAST, strict=True)}
    assert len(scales) == 1
    assert max(b["height"] for b in boxes) == pytest.approx(0.62 * 1080)
    assert all(b["left"] >= 0 and b["left"] + b["width"] <= 1920 for b in boxes)
    # A very wide canvas is limited by height, a narrow one by width; nobody leaves the picture at rest.
    narrow = stage_layout([tuple(rigs[c][0].view_box) for c in CAST], (270, 480))
    assert sum(b["width"] for b in narrow) == pytest.approx(0.9 * 270, abs=0.01)


# --- the plan ---------------------------------------------------------------------------------------------------


def test_the_plan_puts_every_action_in_shot_frames(rigs: dict) -> None:
    actions = [
        _act("bobbin", "point", 320, 10, direction="left"),
        _act("bobbin", "idle", 300, 48),
        _act("bobbin", "blink", 330, 6),
        _act("tuff", "walk", 300, 24, to_x=0.5),
        _act("tuff", "walk", 324, 12, to_x=0.75),
        _act("stilt", "hold", 310, 5),
    ]
    plan = build_shot_plan(_shot(actions, start=300), rigs, None, CANVAS, 12)
    assert (plan["frames"], plan["fps"], plan["canvas"], plan["cycle_step"]) == (48, 12, [480, 270], 1)
    assert plan["camera"] == {"zoom_start": 1.0, "zoom_end": 1.0, "pan_x": 0.0, "pan_y": 0.0}
    bobbin, stilt, tuff = plan["actors"]
    assert [a["id"] for a in plan["actors"]] == list(CAST)
    assert [(s["primitive"], s["start"], s["end"]) for s in bobbin["body"]] == [("idle", 0, 48), ("point", 20, 30)]
    assert bobbin["body"][1]["side"] == "l"
    assert bobbin["blink"] == [{"start": 30, "end": 36, "closed_start": 32, "closed_end": 34}]
    assert stilt["body"] == [{"primitive": "hold", "start": 10, "end": 15}]
    # A walk with no from_x starts where the actor stands; the next walk starts where the first one ended.
    first, second = tuff["body"]
    assert (first["from_x"], first["to_x"], second["from_x"], second["to_x"]) == (360.0, 240.0, 240.0, 360.0)
    assert tuff["start_x"] == tuff["home_x"] == 360.0
    assert first["steps"] >= 2 and isinstance(first["steps"], int)


def test_point_aims_at_the_named_actor_or_at_the_middle(rigs: dict) -> None:
    def side(actor: str, **params: Any) -> str:
        plan = build_shot_plan(_shot([_act(actor, "point", 0, 10, **params)]), rigs, None, CANVAS, 12)
        return next(a for a in plan["actors"] if a["id"] == actor)["body"][0]["side"]

    assert side("bobbin") == "r" and side("tuff") == "l"
    assert side("stilt", at="bobbin") == "l" and side("stilt", at="tuff") == "r"
    assert side("tuff", direction="right") == "r"


def test_talk_binds_to_its_line_and_visemes_become_shot_frames(rigs: dict) -> None:
    shot = _shot(
        [_act("bobbin", "talk", 310, 30), _act("stilt", "talk", 300, 10, line_id="l_stilt")],
        dialogue=[
            _line("l_one", "bobbin", 312, 10),
            _line("l_two", "bobbin", 326, 8),
            _line("l_stilt", "stilt", 340, 6),
        ],
        start=300,
    )
    timing = _timing("l_one", 312, 10, [(316, "D"), (312, "B"), (319, "G"), (320, "H"), (321, "X")])
    plan = build_shot_plan(shot, rigs, timing, CANVAS, 12)
    bobbin, stilt, _ = plan["actors"]
    (talk,) = bobbin["talk"]
    assert (talk["start"], talk["end"]) == (10, 40)
    one, two = talk["lines"]
    # Sorted, moved to shot frames, and G and H replaced because the spike rigs do not draw them.
    assert one == {
        "line_id": "l_one",
        "start": 12,
        "end": 22,
        "cues": [[12, "B"], [16, "D"], [19, "B"], [20, "C"], [21, "X"]],
    }
    assert two == {"line_id": "l_two", "start": 26, "end": 34, "cues": None}  # no visemes: the runtime cycles
    assert stilt["talk"][0]["lines"][0]["line_id"] == "l_stilt"  # named by params.line_id, outside its own window


BAD_SHOTS: dict[str, tuple[dict, str]] = {
    "unknown primitive": (_shot([_act("bobbin", "moonwalk", 0, 5)]), "'moonwalk' is not an action primitive"),
    "primitive not drawn yet": (_shot([_act("bobbin", "jump", 0, 5)]), "cannot draw 'jump' yet. It can draw: hold"),
    "unknown primitive after good ones": (
        _shot([_act("bobbin", "idle", 0, 5), _act("tuff", "idle", 0, 5), _act("stilt", "wiggle", 0, 5)]),
        r"action 3 \(wiggle for stilt\)",
    ),
    "unknown param": (_shot([_act("bobbin", "idle", 0, 5, speed=2)]), "idle does not know params.speed"),
    "unknown walk param": (
        _shot([_act("bobbin", "walk", 0, 5, to_x=0.5, gait="run")]),
        "walk does not know params.gait",
    ),
    "actor not in the shot": (_shot([_act("ghost", "idle", 0, 5)]), "not in characters_present"),
    "no rig": (_shot([], cast=("bobbin", "nobody")), "no rig was given for character nobody"),
    "nobody in the shot": (_shot([], cast=()), "no characters_present"),
    "character listed twice": (_shot([], cast=("bobbin", "bobbin")), "lists a character twice"),
    "action past the end": (_shot([_act("bobbin", "idle", 40, 9)]), "action 1 runs over frames 40 to 49, outside"),
    "action before the start": (_shot([_act("bobbin", "idle", 290, 12)], start=300), "outside the shot"),
    "talk with no line": (_shot([_act("bobbin", "talk", 0, 10)]), "bobbin has no dialogue line during these frames"),
    "talk with another speaker's line": (
        _shot([_act("bobbin", "talk", 0, 10, line_id="l_x")], dialogue=[_line("l_x", "stilt", 0, 10)]),
        "no line 'l_x' spoken by bobbin",
    ),
    "walk with no target": (_shot([_act("bobbin", "walk", 0, 10)]), "a walk needs params.to_x"),
    "walk far outside": (
        _shot([_act("bobbin", "walk", 0, 10, to_x=3)]),
        "params.to_x is 3; it must be from -0.5 to 1.5",
    ),
    "walk target not a number": (_shot([_act("bobbin", "walk", 0, 10, to_x=True)]), "params.to_x must be a number"),
    "two walks at once": (
        _shot([_act("bobbin", "walk", 0, 10, to_x=0.5), _act("bobbin", "walk", 5, 10, to_x=0.2)]),
        "two walks at the same time",
    ),
    "point both ways": (_shot([_act("bobbin", "point", 0, 5, direction="left", at="tuff")]), "not both"),
    "point at self": (_shot([_act("bobbin", "point", 0, 5, at="bobbin")]), "must name another character"),
    "point sideways": (_shot([_act("bobbin", "point", 0, 5, direction="up")]), "must be 'left' or 'right'"),
    "too long": (_shot([], frames=1441), r"1441 frames long.*at most 1440 frames \(120 seconds at 12"),
    "not the episode schema": (_shot([]) | {"mood": "sad"}, "does not follow the episode schema"),
}


@pytest.mark.parametrize("name", sorted(BAD_SHOTS))
def test_a_shot_that_cannot_be_drawn_is_refused_in_plain_words(name: str, rigs: dict) -> None:
    shot, message = BAD_SHOTS[name]
    with pytest.raises(ShotError, match=message):
        build_shot_plan(shot, rigs, None, CANVAS, 12)


def test_every_schema_primitive_is_either_drawn_or_refused_by_name(rigs: dict) -> None:
    schema = json.loads((Path(__file__).resolve().parents[1] / "docs/animation-studio/episode.schema.json").read_text())
    assert set(schema["$defs"]["action"]["properties"]["primitive"]["enum"]) == {
        *SUPPORTED_PRIMITIVES,
        *LATER_PRIMITIVES,
    }
    assert SUPPORTED_PRIMITIVES == ("hold", "idle", "blink", "talk", "walk", "point")
    for primitive in LATER_PRIMITIVES:
        with pytest.raises(ShotError, match=f"cannot draw '{primitive}' yet"):
            build_shot_plan(_shot([_act("bobbin", primitive, 0, 5)]), rigs, None, CANVAS, 12)


def test_an_unknown_primitive_stops_the_shot_before_any_render(rigs: dict, tmp_path: Path, monkeypatch) -> None:
    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("the renderer was started")

    monkeypatch.setattr(shot_mod, "render_scene", never)
    bad = _shot([_act("bobbin", "idle", 0, 5), _act("tuff", "cartwheel", 10, 5)])
    with pytest.raises(ShotError, match="'cartwheel' is not an action primitive"):
        render_shot(bad, rigs, FILL, None, CANVAS, 12, tmp_path / "x.mp4")
    with pytest.raises(ShotError, match="1441 frames long"):
        render_shot(_shot([], frames=1441), rigs, FILL, None, CANVAS, 12, tmp_path / "x.mp4")
    assert not list(tmp_path.iterdir())


def test_timing_that_disagrees_with_the_shot_is_refused(rigs: dict) -> None:
    shot = _shot([_act("bobbin", "talk", 10, 20)], dialogue=[_line("l_one", "bobbin", 10, 20)])
    cases = {
        "outside the line": (_timing("l_one", 10, 20, [(30, "D")]), "mouth shape at frame 30, outside the line"),
        "before the line": (_timing("l_one", 10, 20, [(2, "D")]), "Viseme frames are episode frames"),
        "another window": (_timing("l_one", 12, 20, [(14, "D")]), "the timing file says frame 12 for 20"),
        "another frame rate": (_timing("l_one", 10, 20, [(12, "D")], fps=24), "measured at 24 frames a second"),
        "not the contract": ({"fps": 12, "lines": [{"line_id": "l_one"}]}, "does not follow the timing contract"),
    }
    for timing, message in cases.values():
        with pytest.raises(ShotError, match=message):
            build_shot_plan(shot, rigs, timing, CANVAS, 12)
    # A line the timing file does not know, or knows with no visemes, falls back to the cycle.
    for timing in (None, _timing("l_other", 0, 5, [(1, "D")]), _timing("l_one", 10, 20, [])):
        plan = build_shot_plan(shot, rigs, timing, CANVAS, 12)
        assert plan["actors"][0]["talk"][0]["lines"][0]["cues"] is None


def test_bad_canvas_frame_rate_rig_and_background_are_refused(rigs: dict, tmp_path: Path) -> None:
    good = _shot([])
    for canvas in ((481, 270), (480, 0), (4000, 270)):
        with pytest.raises(ShotError, match="canvas"):
            build_shot_plan(good, rigs, None, canvas, 12)
    with pytest.raises(ShotError, match="61 frames a second"):
        build_shot_plan(good, rigs, None, CANVAS, 61)
    manifest, svg_text = rigs["bobbin"]
    broken = dict(rigs) | {"bobbin": (manifest, svg_text.replace('id="head"', 'id="noggin"'))}
    with pytest.raises(ShotError, match="the rig of bobbin is broken: part head"):
        build_shot_plan(good, broken, None, CANVAS, 12)
    for background in ("blue", "data:text/html;base64,AAAA", "url(http://example.invalid/x.png)", tmp_path / "x.gif"):
        with pytest.raises(ShotError, match="background"):
            shot_html(good, rigs, background, None, CANVAS, 12)
    with pytest.raises(ShotError, match="does not exist"):
        shot_html(good, rigs, tmp_path / "missing.png", None, CANVAS, 12)
    huge = "data:image/png;base64," + "A" * MAX_HTML_CHARS
    with pytest.raises(ShotError, match="renderer takes at most 1000000"):
        shot_html(good, rigs, huge, None, CANVAS, 12)


def _png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def test_the_scene_holds_the_cast_in_order_the_background_and_the_runtime(rigs: dict, tmp_path: Path) -> None:
    shot, timing = demo_shot()
    html = shot_html(shot, rigs, FILL, timing, (1920, 1080), 24)
    assert html == shot_html(shot, rigs, FILL, timing, (1920, 1080), 24)
    assert len(html) < MAX_HTML_CHARS // 10
    order = [html.index(f'data-actor="{name}"') for name in CAST]
    assert order == sorted(order)
    assert html.count("<svg") == 3 and "<?xml" not in html and "__shotScene" in html
    assert SCENE_JS.read_text(encoding="utf-8") in html
    assert f"background: {FILL}" in html and "<img" not in html
    image = tmp_path / "bg.png"
    image.write_bytes(_png(4, 4, (200, 30, 30)))
    uri = "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()
    for background in (image, str(image), uri):
        assert f'<img id="bg" alt="" src="{uri}">' in shot_html(shot, rigs, background, timing, (1920, 1080), 24)


@pytest.mark.parametrize(("fps", "frames"), [(24, 144), (24, 1), (30, 3600), (25, 37), (60, 7201 // 2), (12, 1440)])
def test_the_render_is_asked_for_exactly_the_frames_of_the_shot(fps, frames, rigs, tmp_path, monkeypatch) -> None:
    seen = {}

    def fake(spec, out_path, *, timeout_s):
        seen.update(frames=spec.frame_count, size=(spec.width, spec.height), fps=spec.fps, timeout=timeout_s)
        return shot_mod.RenderResult(
            path=out_path, frames=spec.frame_count, width=spec.width, height=spec.height, fps=fps
        )

    monkeypatch.setattr(shot_mod, "render_scene", fake)
    out = render_shot(_shot([], frames=frames), rigs, FILL, None, CANVAS, fps, tmp_path / "s.mp4")
    assert out == tmp_path / "s.mp4"
    assert seen == {"frames": frames, "size": CANVAS, "fps": fps, "timeout": 1800.0}


def test_the_demo_shot_is_six_seconds_with_all_six_primitives(rigs: dict) -> None:
    shot, timing = demo_shot()
    assert shot.duration_frames == 144 and timing.fps == 24
    assert {a.primitive for a in shot.actions} == set(SUPPORTED_PRIMITIVES)
    plan = build_shot_plan(shot, rigs, timing, (1920, 1080), 24)
    talkers = [a["id"] for a in plan["actors"] if a["talk"]]
    walkers = [a["id"] for a in plan["actors"] if any(s["primitive"] == "walk" for s in a["body"])]
    assert talkers == ["bobbin", "stilt"] and walkers == ["tuff"]


# --- pose maths, run under node -------------------------------------------------------------------------------

_NODE_SCRIPT = """
const fs = require("fs");
(0, eval)(fs.readFileSync(process.argv[1], "utf8"));
const P = globalThis.__shotPose;
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const out = { poses: [], raw: [], camera: [], calls: [] };
for (const [actor, frame] of input.frames) {
  out.poses.push(P.poseAt(input.plan, input.plan.actors[actor], frame));
  out.raw.push(P.rawPoseAt(input.plan, input.plan.actors[actor], frame));
}
for (const frame of input.camera || []) out.camera.push(P.cameraAt(input.plan, frame));
for (const [name, ...args] of input.calls || []) out.calls.push(P[name](...args));
process.stdout.write(JSON.stringify(out));
"""


def _node(plan: dict, frames: list[tuple[int, int]], **more: Any) -> dict:
    done = subprocess.run(
        [NODE, "-e", _NODE_SCRIPT, str(SCENE_JS)],
        input=json.dumps({"plan": plan, "frames": frames, **more}),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-800:]
    return json.loads(done.stdout)


def _poses(plan: dict, actor: int, frames: list[int]) -> list[dict]:
    return _node(plan, [(actor, f) for f in frames])["poses"]


@needs_node
def test_the_maths_half_of_the_runtime_runs_without_a_browser() -> None:
    calls = [["easeInOut", 0], ["easeInOut", 0.5], ["easeInOut", 1], ["easeInOut", 7], ["easeOutBack", 1]]
    calls += [["trapezoid", 0, 0.2], ["trapezoid", 0.5, 0.2], ["trapezoid", 1, 0.2]]
    plan = {"actors": []}
    got = _node(plan, [], calls=calls)["calls"]
    assert got[:4] == [0, 0.5, 1, 1]
    assert got[4] == pytest.approx(1) and got[5:] == pytest.approx([0, 0.5, 1])
    # easeOutBack runs past 1 before it settles: that is the overshoot.
    assert max(_node(plan, [], calls=[["easeOutBack", u / 20] for u in range(21)])["calls"]) > 1.05


@needs_node
def test_rotations_are_clamped_to_each_parts_range(rigs: dict) -> None:
    plan = build_shot_plan(_shot([_act("tuff", "point", 0, 20, direction="left")]), rigs, None, CANVAS, 12)
    free = _poses(plan, 2, [10])[0]
    assert free["rotate"]["arm_l"] == pytest.approx(70) and free["rotate"]["forearm_l"] == pytest.approx(22)
    tight = copy.deepcopy(plan)
    for part in tight["actors"][2]["rig"]["parts"]:
        part["rotate_deg"] = [-5, 5] if part["id"] == "arm_l" else [0, 0] if part["id"] == "forearm_l" else [-1, 90]
    tight["actors"][2]["rig"]["parts"] = [p for p in tight["actors"][2]["rig"]["parts"] if p["id"] != "head"]
    got = _node(tight, [(2, 10)])
    held, raw = got["poses"][0], got["raw"][0]
    assert raw["rotate"]["arm_l"] == pytest.approx(70)  # the pose function asked for 70 ...
    assert held["rotate"]["arm_l"] == 5 and held["rotate"]["forearm_l"] == 0  # ... the rig allows 5 and 0
    assert held["rotate"]["arm_r"] == -1 and held["rotate"]["body"] == -1
    assert "head" in raw["rotate"] and "head" not in held["rotate"]  # a part the rig lacks is left out


@needs_node
@pytest.mark.parametrize("rig_id", CAST)
def test_no_primitive_asks_a_committed_rig_for_more_than_it_allows(rig_id: str, rigs: dict) -> None:
    """Clamping is a guard. If a pose function hit it on a real rig, the motion would flatten without a word."""
    actions = [
        _act(rig_id, "idle", 0, 120),
        _act(rig_id, "walk", 0, 30, from_x=1.2, to_x=0.2),
        _act(rig_id, "walk", 30, 20, to_x=0.9),
        _act(rig_id, "point", 50, 20, direction="left"),
        _act(rig_id, "point", 70, 20, direction="right"),
        _act(rig_id, "talk", 20, 90),
        _act(rig_id, "blink", 60, 6),
        _act(rig_id, "hold", 85, 10),
    ]
    plan = build_shot_plan(
        _shot(actions, dialogue=[_line("l_one", rig_id, 20, 90)], cast=(rig_id,), frames=120), rigs, None, CANVAS, 12
    )
    got = _node(plan, [(0, f) for f in range(120)])
    limits = {p["id"]: p["rotate_deg"] for p in plan["actors"][0]["rig"]["parts"]}
    moved = set()
    for raw, held in zip(got["raw"], got["poses"], strict=True):
        assert raw["rotate"] == held["rotate"]
        for part, deg in raw["rotate"].items():
            assert limits[part][0] <= deg <= limits[part][1]
            if abs(deg) > 1:
                moved.add(part)
    assert moved == set(limits)  # every part of the rig is used by some primitive


@needs_node
def test_the_mouth_follows_the_viseme_list(rigs: dict) -> None:
    shot = _shot([_act("bobbin", "talk", 304, 30)], dialogue=[_line("l_one", "bobbin", 310, 12)], start=300)
    timing = _timing("l_one", 310, 12, [(312, "B"), (315, "D"), (316, "E"), (320, "X")])
    plan = build_shot_plan(shot, rigs, timing, CANVAS, 12)
    mouths = "".join(p["mouth"] for p in _poses(plan, 0, list(range(40))))
    #        frame: 0         10        20        30
    assert mouths == "XXXXXXXXXXXXBBBDEEEEXXXXXXXXXXXXXXXXXXXX"
    # Rest before the first cue, each shape held until the next one, rest after the line and outside the talk.


@needs_node
def test_a_line_with_no_visemes_gets_an_open_and_close_cycle(rigs: dict) -> None:
    shot = _shot([_act("stilt", "talk", 4, 20)], dialogue=[_line("l_one", "stilt", 2, 40)], frames=60)
    slow = build_shot_plan(shot, rigs, None, CANVAS, 24)
    assert slow["cycle_step"] == 2
    mouths = "".join(p["mouth"] for p in _poses(slow, 1, list(range(30))))
    # The cycle counts from the start of the line (frame 2) and shows only while the talk action runs (4 to 24).
    assert mouths == "XXXXCCDDCCAACCDDCCAACCDDXXXXXX"
    fast = build_shot_plan(shot, rigs, None, CANVAS, 12)
    assert "".join(p["mouth"] for p in _poses(fast, 1, list(range(4, 12)))) == "DCACDCAC"


@needs_node
def test_a_blink_closes_the_eyes_only_in_its_closed_frames(rigs: dict) -> None:
    plan = build_shot_plan(_shot([_act("bobbin", "blink", 10, 8)]), rigs, None, CANVAS, 24)
    eyes = [p["eyes"] for p in _poses(plan, 0, list(range(8, 20)))]
    assert eyes == ["open"] * 4 + ["closed"] * 3 + ["open"] * 5


@needs_node
def test_idle_breathes_and_fades_in_and_out(rigs: dict) -> None:
    plan = build_shot_plan(_shot([_act("bobbin", "idle", 6, 36)]), rigs, None, CANVAS, 12)
    poses = _poses(plan, 0, list(range(48)))
    sink = [p["translate"].get("body", [0, 0])[1] for p in poses]
    assert sink[:6] == [0] * 6 and sink[42:] == [0] * 6  # at rest outside the action
    assert max(sink) > 4 and all(0 <= s <= 6.001 for s in sink)
    assert 0 < sink[6] < sink[9] and sink[41] < 1.5  # eased in and out, no jump at either edge
    steps = [abs(a - b) for a, b in zip(sink, sink[1:], strict=False)]
    assert max(steps) < 2.5


@needs_node
def test_walk_moves_with_a_soft_start_and_stop_and_steps_on_alternate_legs(rigs: dict) -> None:
    plan = build_shot_plan(_shot([_act("tuff", "walk", 6, 30, from_x=1.0, to_x=0.5)]), rigs, None, CANVAS, 12)
    walk = plan["actors"][2]["body"][0]
    assert (walk["from_x"], walk["to_x"]) == (480.0, 240.0)
    poses = _poses(plan, 2, list(range(48)))
    xs = [p["x"] for p in poses]
    assert xs[:7] == [480.0] * 7 and xs[36:] == [240.0] * 12  # waits at from_x, stays at to_x
    moves = [a - b for a, b in zip(xs[6:36], xs[7:37], strict=True)]
    assert all(m >= 0 for m in moves) and sum(moves) == pytest.approx(240)
    assert moves[0] < moves[10] / 3 and moves[-1] < moves[10] / 3  # slow at both ends, not a constant slide
    lifted = [
        "l"
        if p["translate"].get("leg_l", [0, 0])[1] < -3
        else "r"
        if p["translate"].get("leg_r", [0, 0])[1] < -3
        else "-"
        for p in poses
    ]
    order = [side for i, side in enumerate(lifted) if side != "-" and (i == 0 or lifted[i - 1] != side)]
    assert len(order) == walk["steps"] and all(a != b for a, b in zip(order, order[1:], strict=False))
    assert min(p["root_offset"][1] for p in poses) < -5  # the body rises in the middle of a step
    squashed = [p["root_scale"] for p in poses if p["root_scale"][1] < 0.99]
    assert squashed and all(sx > 1 for sx, _ in squashed)  # a landing squashes: shorter and wider
    assert poses[40]["rotate"] == {} and poses[40]["root_scale"] == [1, 1]


@needs_node
def test_point_dips_overshoots_holds_and_returns(rigs: dict) -> None:
    plan = build_shot_plan(_shot([_act("bobbin", "point", 0, 40, direction="right")]), rigs, None, CANVAS, 12)
    arm = [p["rotate"].get("arm_r", 0) for p in _poses(plan, 0, list(range(44)))]
    assert max(arm[:5]) > 3  # anticipation: the arm first moves the other way
    assert min(arm) < -72  # overshoot past the pose
    assert arm[20:32] == pytest.approx([-70] * 12)  # then holds it
    assert abs(arm[39]) < 4 and arm[40:] == [0, 0, 0, 0]
    left = build_shot_plan(_shot([_act("bobbin", "point", 0, 40, direction="left")]), rigs, None, CANVAS, 12)
    assert _poses(left, 0, [25])[0]["rotate"]["arm_l"] == pytest.approx(70)


@needs_node
def test_hold_freezes_the_pose_from_the_frame_before_it(rigs: dict) -> None:
    moving = [_act("stilt", "point", 0, 20, direction="right"), _act("stilt", "walk", 30, 18, to_x=0.9)]
    dialogue = [_line("l_one", "stilt", 12, 20)]
    free = build_shot_plan(_shot([*moving, _act("stilt", "talk", 12, 20)], dialogue=dialogue), rigs, None, CANVAS, 12)
    held = build_shot_plan(
        _shot([*moving, _act("stilt", "talk", 12, 20), _act("stilt", "hold", 10, 20)], dialogue=dialogue),
        rigs,
        None,
        CANVAS,
        12,
    )
    frames = list(range(48))
    free_poses, held_poses = _poses(free, 1, frames), _poses(held, 1, frames)
    assert free_poses[:10] == held_poses[:10] and free_poses[30:] == held_poses[30:]
    body = [{k: v for k, v in p.items() if k not in ("mouth",)} for p in held_poses]
    assert all(body[f] == body[9] for f in range(10, 30))  # twenty identical frames: the arm stays up
    assert body[9]["rotate"]["arm_r"] == pytest.approx(-70)
    assert free_poses[25]["rotate"]["arm_r"] > -30  # without the hold the point is over; only the talking hand is up
    # An action that starts during a hold takes over from it: the one that started last is shown.
    over = build_shot_plan(
        _shot([moving[0], _act("stilt", "hold", 10, 20), _act("stilt", "walk", 20, 10, to_x=0.9)]),
        rigs,
        None,
        CANVAS,
        12,
    )
    walked = _poses(over, 1, [19, 25])
    assert walked[0]["x"] == 240.0 and walked[1]["x"] > 260 and "leg_l" in walked[1]["rotate"]
    # The body is frozen, the mouth is not: a held character can still speak.
    assert len({p["mouth"] for p in held_poses[12:30]}) > 1
    # A hold from the first frame holds the rest pose.
    rest = build_shot_plan(_shot([_act("stilt", "idle", 0, 48), _act("stilt", "hold", 0, 48)]), rigs, None, CANVAS, 12)
    assert all(p["rotate"] == {} and p["translate"] == {} for p in _poses(rest, 1, frames))


@needs_node
def test_a_pose_depends_on_the_frame_index_alone(rigs: dict) -> None:
    shot, timing = demo_shot()
    plan = build_shot_plan(shot, rigs, timing, (1920, 1080), 24)
    frames = [(a, f) for a in range(3) for f in range(0, 144, 7)]
    forward = _node(plan, frames)["poses"]
    backward = _node(plan, frames[::-1])["poses"][::-1]
    assert forward == backward


@needs_node
def test_the_camera_zooms_at_constant_speed_and_pans(rigs: dict) -> None:
    shot = _shot([], frames=11)
    shot["camera"] = {"shot_type": "medium", "zoom_start": 1.0, "zoom_end": 1.5, "pan_x": 0.5, "pan_y": -1}
    plan = build_shot_plan(shot, rigs, None, CANVAS, 12)
    first, middle, last = _node(plan, [], camera=[0, 5, 10])["camera"]
    assert (first["zoom"], middle["zoom"], last["zoom"]) == pytest.approx((1.0, 1.25, 1.5))
    assert (first["cx"], first["cy"]) == (360, 0) == (last["cx"], last["cy"])


# --- real renders ---------------------------------------------------------------------------------------------

_FPS = 12
_CLIP_FRAMES = 48


def _primitives_shot() -> tuple[dict, dict]:
    """Each actor does its primitives one after another, each in its own third of the picture."""
    actions = [
        _act("bobbin", "idle", 0, 16),
        _act("bobbin", "blink", 20, 6),
        _act("bobbin", "talk", 30, 16),
        _act("stilt", "point", 0, 20, direction="right"),
        _act("stilt", "hold", 10, 30),
        _act("tuff", "walk", 4, 36, from_x=0.92, to_x=0.75),
    ]
    shot = _shot(actions, dialogue=[_line("l_one", "bobbin", 30, 16)], frames=_CLIP_FRAMES)
    return shot, _timing("l_one", 30, 16, [(32, "D"), (36, "B"), (38, "D"), (42, "X")])


def _frames(path: Path) -> list[bytes]:
    raw = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    ).stdout
    size = CANVAS[0] * CANVAS[1] * 3
    assert len(raw) % size == 0
    return [raw[i : i + size] for i in range(0, len(raw), size)]


def _changed(a: bytes, b: bytes, box: tuple[int, int, int, int]) -> int:
    """Pixels inside ``box`` (left, top, right, bottom) whose red, green or blue differs clearly."""
    left, top, right, bottom = box
    count = 0
    for y in range(max(0, top), min(CANVAS[1], bottom)):
        row = y * CANVAS[0] * 3
        for i in range(row + max(0, left) * 3, row + min(CANVAS[0], right) * 3, 3):
            if abs(a[i] - b[i]) > 40 or abs(a[i + 1] - b[i + 1]) > 40 or abs(a[i + 2] - b[i + 2]) > 40:
                count += 1
    return count


def _render_with_one_retry(*args: Any, **kwargs: Any) -> Path:
    try:
        return render_shot(*args, **kwargs)
    except GraphicsRenderError as exc:  # a loaded machine can miss the wall-clock limit once
        if "wall-clock" not in str(exc) and "timed out" not in str(exc):
            raise
        return render_shot(*args, **kwargs)


@pytest.fixture(scope="module")
def clip(rigs: dict, tmp_path_factory, chromium) -> tuple[Path, list[bytes], dict]:
    if not (FFMPEG and FFPROBE):
        pytest.skip("ffmpeg/ffprobe not on PATH")
    shot, timing = _primitives_shot()
    out = tmp_path_factory.mktemp("shot") / "primitives.mp4"
    _render_with_one_retry(shot, rigs, FILL, timing, CANVAS, _FPS, out)
    return out, _frames(out), build_shot_plan(shot, rigs, timing, CANVAS, _FPS)


# One third of the picture per actor. tuff walks inside the right third; stilt points inside the middle third.
_ZONE = {"bobbin": (0, 0, 180, 270), "stilt": (182, 0, 298, 270), "tuff": (300, 0, 480, 270)}
# (actor, frame A, frame B): the primitive is why the two frames differ.
_PIXEL_CASES = {
    "idle": ("bobbin", 0, 5),  # the breathing bob: frame 5 is near the bottom of the first breath
    "blink": ("bobbin", 21, 22),  # eyes open, then the first closed frame
    "talk": ("bobbin", 30, 33),  # rest mouth, then mouth D
    "walk": ("tuff", 4, 20),  # before the first step, then mid-walk
    "point": ("stilt", 0, 9),  # at rest, then the arm is up
    "hold": ("stilt", 30, 44),  # still holding the raised arm, then at rest after the hold ends
}


@pytest.mark.render
@needs_ffmpeg
def test_the_shot_file_is_h264_with_exactly_the_shots_frames(clip) -> None:
    path, frames, _ = clip
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries"]
        + ["stream=codec_name,pix_fmt,width,height,r_frame_rate,nb_read_frames", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert (stream["codec_name"], stream["pix_fmt"], stream["width"], stream["height"]) == ("h264", "yuv420p", 480, 270)
    assert stream["r_frame_rate"] == "12/1" and int(stream["nb_read_frames"]) == _CLIP_FRAMES == len(frames)
    audio = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert audio.stdout.strip() == ""  # silent by design: the mix stage adds sound


@pytest.mark.render
@needs_ffmpeg
@pytest.mark.parametrize("primitive", SUPPORTED_PRIMITIVES)
def test_each_primitive_changes_pixels_between_two_frames(primitive: str, clip) -> None:
    _, frames, _ = clip
    actor, before, after = _PIXEL_CASES[primitive]
    assert _changed(frames[before], frames[after], _ZONE[actor]) > 25, f"{primitive} drew the same picture twice"


@pytest.mark.render
@needs_ffmpeg
def test_a_held_actor_does_not_move_and_actors_at_rest_do_not_change(clip) -> None:
    _, frames, _ = clip
    # Exact stillness is proved on the poses (node tests). Here H.264 may leave a pixel or two of noise.
    assert _changed(frames[14], frames[36], _ZONE["stilt"]) < 5  # 22 frames apart inside the hold
    assert _changed(frames[26], frames[28], _ZONE["bobbin"]) < 5  # between blink and talk: at rest
    assert _changed(frames[42], frames[47], _ZONE["tuff"]) < 5  # after the walk: standing still
    # The hold shows the pose of the frame before it. Frame 9 follows motion, so H.264 leaves a pixel or two of noise.
    assert _changed(frames[9], frames[30], _ZONE["stilt"]) < 5


@pytest.mark.render
@needs_ffmpeg
def test_a_talking_frame_differs_from_a_closed_mouth_frame_in_the_mouth_region(clip, rigs: dict) -> None:
    _, frames, plan = clip
    box = plan["actors"][0]["box"]
    manifest = rigs["bobbin"][0]
    scale = box["width"] / manifest.view_box[2]
    # bobbin's mouths are drawn around (210, 270) in its view box; the region is that point and 34 units around it.
    cx = box["left"] + (210 - manifest.view_box[0]) * scale
    cy = box["top"] + (270 - manifest.view_box[1]) * scale
    reach = 34 * scale
    mouth = (int(cx - reach), int(cy - reach), int(cx + reach) + 1, int(cy + reach) + 1)
    closed, open_wide, teeth = frames[30], frames[33], frames[36]
    assert _changed(closed, open_wide, mouth) > 12  # X against D
    assert _changed(open_wide, teeth, mouth) > 8  # D against B: the shapes really switch
    assert _changed(frames[26], frames[28], mouth) < 3  # two closed-mouth frames at rest: no change


@pytest.mark.render
@needs_ffmpeg
def test_the_same_frame_rendered_twice_gives_identical_bytes(clip, rigs: dict, tmp_path: Path) -> None:
    first, frames, _ = clip
    shot, timing = _primitives_shot()
    second = _render_with_one_retry(shot, rigs, FILL, timing, CANVAS, _FPS, tmp_path / "again.mp4")
    assert second.read_bytes() == first.read_bytes()
    again = _frames(second)
    assert len(again) == len(frames) and all(a == b for a, b in zip(again, frames, strict=True))


@pytest.mark.render
@needs_ffmpeg
def test_an_image_background_fills_the_picture_and_the_camera_zooms_in(rigs: dict, tmp_path: Path, chromium) -> None:
    image = tmp_path / "bg.png"
    image.write_bytes(_png(16, 9, (200, 30, 30)))
    shot = _shot([], cast=("stilt",), frames=3)
    shot["camera"] = {"shot_type": "medium", "zoom_start": 1.0, "zoom_end": 1.6}
    out = _render_with_one_retry(shot, rigs, image, None, CANVAS, _FPS, tmp_path / "bg.mp4")
    first, _, last = _frames(out)
    for frame in (first, last):
        for x, y in ((3, 3), (476, 3), (3, 266), (476, 266)):
            r, g, b = frame[(y * 480 + x) * 3 : (y * 480 + x) * 3 + 3]
            assert r > 150 and g < 80 and b < 80, f"corner ({x}, {y}) is not the red background"

    def not_red(frame: bytes) -> int:
        return sum(1 for i in range(0, len(frame), 3) if not (frame[i] > 150 and frame[i + 1] < 80))

    # At zoom 1.6 the character covers about 1.6 x 1.6 times the pixels (less what leaves the picture).
    assert not_red(first) > 1500
    assert not_red(last) > 1.8 * not_red(first)
