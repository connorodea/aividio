"""The character-explainer pipeline definition is a chain that can run: every input has a producer, every schema
reference resolves, every repo path it names exists, and `implemented` is true for a stage only when the real CLI
parser accepts that stage's own argv."""

import contextlib
import copy
import io
import json
import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
PIPELINE_DIR = ROOT / "docs" / "animation-studio" / "pipeline"
PIPELINE = PIPELINE_DIR / "character_explainer.pipeline.json"
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
BUILT = {"brief", "research", "cast", "script", "shotplan", "voice", "timing", "bind", "validate", "publish"}
_STATUS_ORDER = [
    "script_approved",
    "shotplan_approved",
    "assets_approved",
    "audio_approved",
    "rendered",
    "qa_pass",
    "human_approved",
    "published",
]


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def problems(doc: dict) -> list[str]:
    """Every way the chain is broken, as plain sentences. An empty list means the chain is whole."""
    out: list[str] = []
    stages = doc["stages"]
    ids = [s["id"] for s in stages]
    out += [f"stage id {i} is used twice" for i in sorted({i for i in ids if ids.count(i) > 1})]
    produced = {s["id"]: {o["name"] for o in s["outputs"]} for s in stages}
    seen: set[str] = set()
    for stage in stages:
        sid = stage["id"]
        needs: set[str] = set()
        for item in stage["inputs"]:
            kind, _, ref = item["from"].partition(":")
            if kind == "param":
                if ref not in doc["params"]:
                    out.append(f"{sid}: input {item['name']} reads param {ref}, which is not declared")
                continue
            src, _, name = ref.partition(".")
            needs.add(src)
            if name not in produced.get(src, set()):
                out.append(f"{sid}: input {item['name']} reads {ref}, which no stage writes")
        for dep in stage["depends_on"]:
            if dep not in produced:
                out.append(f"{sid}: depends on {dep}, which is not a stage")
            elif dep not in seen:
                out.append(f"{sid}: depends on {dep}, which is listed after it")
        for src in sorted(needs - set(stage["depends_on"])):
            out.append(f"{sid}: reads from {src} but does not depend on it")
        seen.add(sid)
    try:
        TopologicalSorter({s["id"]: set(s["depends_on"]) for s in stages}).prepare()
    except CycleError as exc:
        out.append(f"the stages form a cycle: {exc.args[1]}")
    return out


def _resolve_schema(ref: str) -> object:
    path, _, pointer = ref.partition("#")
    node: object = _load(ROOT / path)
    for part in [p for p in pointer.split("/") if p]:
        node = node[part]  # type: ignore[index]
    return node


@pytest.fixture(scope="module")
def doc() -> dict:
    return _load(PIPELINE)


def test_definition_matches_its_schema(doc: dict) -> None:
    schema = _load(PIPELINE_DIR / "pipeline.schema.json")
    Draft202012Validator.check_schema(schema)
    errors = [
        f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in Draft202012Validator(schema).iter_errors(doc)
    ]
    assert errors == []


def test_chain_is_whole(doc: dict) -> None:
    assert problems(doc) == []


def test_a_missing_producer_is_reported(doc: dict) -> None:
    broken = copy.deepcopy(doc)
    broken["stages"] = [s for s in broken["stages"] if s["id"] != "voice"]
    found = problems(broken)
    assert "timing: input voice reads voice.voice, which no stage writes" in found
    assert "timing: depends on voice, which is not a stage" in found


def test_an_undeclared_dependency_and_a_cycle_are_reported(doc: dict) -> None:
    broken = copy.deepcopy(doc)
    by_id = {s["id"]: s for s in broken["stages"]}
    by_id["mix"]["depends_on"].remove("voice")
    by_id["brief"]["depends_on"].append("publish")
    found = problems(broken)
    assert "mix: reads from voice but does not depend on it" in found
    assert any(p.startswith("the stages form a cycle") for p in found)


def test_every_schema_reference_resolves_to_a_valid_schema(doc: dict) -> None:
    Draft202012Validator.check_schema(_load(PIPELINE_DIR / "contracts.schema.json"))
    refs = {o["schema"] for s in doc["stages"] for o in s["outputs"] if o["schema"]}
    assert len(refs) > 10
    for ref in sorted(refs):
        node = _resolve_schema(ref)
        assert isinstance(node, dict) and node.get("type") == "object", ref


def test_media_outputs_say_what_a_probe_must_show(doc: dict) -> None:
    for stage in doc["stages"]:
        for output in stage["outputs"]:
            assert (output["schema"] is None) == ("media" in output), f"{stage['id']}.{output['name']}"


def test_every_repo_path_named_exists(doc: dict) -> None:
    named = {p for s in doc["stages"] for p in s["reuses"]} | {
        p for d in doc["decisions"] for p in d.get("evidence", [])
    }
    assert sorted(p for p in named if not (ROOT / p).exists()) == []


def _stand_in(name: str, params: dict) -> str:
    """What a runner would put in place of {name}: the param's default, or a plain word when it has none."""
    default = params.get(name, {}).get("default")
    if isinstance(default, dict) and set(default) == {"width", "height"}:
        return f"{default['width']}x{default['height']}"
    return "x" if default is None else str(default)


def cli_accepts(argv: list[str], params: dict) -> bool:
    """True when the real `video-studio` parser accepts this argv with its placeholders filled in. Nothing runs."""
    from video_studio.cli import build_parser

    words = [_PLACEHOLDER.sub(lambda m: _stand_in(m[1], params), word) for word in argv[1:]]
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            build_parser().parse_args(words)
    except SystemExit:
        return False
    return True


def implemented_problems(doc: dict) -> list[str]:
    """Every stage whose `implemented` flag disagrees with the real CLI parser."""
    out = []
    for stage in doc["stages"]:
        command = stage["command"]
        accepted = cli_accepts(command["argv"], doc["params"])
        if command["implemented"] and not accepted:
            out.append(f"{stage['id']}: marked implemented, but the CLI does not accept {' '.join(command['argv'])}")
        if accepted and not command["implemented"]:
            out.append(f"{stage['id']}: the CLI accepts its command, but it is not marked implemented")
    return out


def test_implemented_flag_matches_the_real_cli_parser_for_each_stage(doc: dict) -> None:
    assert all(s["command"]["argv"][0] == "video-studio" for s in doc["stages"])
    assert implemented_problems(doc) == []
    assert {s["id"] for s in doc["stages"] if s["command"]["implemented"]} == BUILT


def test_one_built_stage_cannot_mark_another_as_built(doc: dict) -> None:
    # `anim` exists and nine of its sub-commands are built; the others must still fail to parse.
    params = doc["params"]
    assert cli_accepts(["video-studio", "anim", "research", "--job-dir", "{job_dir}"], params)
    assert cli_accepts(
        [
            "video-studio",
            "anim",
            "voice",
            "--job-dir",
            "{job_dir}",
            "--language",
            "{language}",
            "--budget-usd",
            "{budget_usd}",
        ],
        params,
    )
    assert cli_accepts(["video-studio", "anim", "timing", "--job-dir", "{job_dir}", "--fps", "{fps}"], params)
    assert cli_accepts(["video-studio", "anim", "bind", "--job-dir", "{job_dir}"], params)
    assert cli_accepts(["video-studio", "anim", "validate", "--job-dir", "{job_dir}"], params)
    assert not cli_accepts(["video-studio", "anim", "rig", "--job-dir", "{job_dir}"], params)
    assert not cli_accepts(["video-studio", "anim", "render", "--draft", "--job", "{job_id}"], params)
    assert not cli_accepts(["video-studio", "anim"], params)
    broken = copy.deepcopy(doc)
    by_id = {s["id"]: s for s in broken["stages"]}
    by_id["rig_build"]["command"]["implemented"] = True
    by_id["script"]["command"]["implemented"] = False
    assert implemented_problems(broken) == [
        "script: the CLI accepts its command, but it is not marked implemented",
        "rig_build: marked implemented, but the CLI does not accept video-studio anim rig --job {job_id}",
    ]


def test_a_built_stage_whose_argv_lacks_a_required_option_is_not_built(doc: dict) -> None:
    params = doc["params"]
    assert not cli_accepts(["video-studio", "anim", "brief", "--job-dir", "{job_dir}"], params)  # no --topic
    assert not cli_accepts(["video-studio", "anim", "brief", "--job", "{job_id}"], params)  # the old argv
    assert not cli_accepts(["video-studio", "anim", "shotplan", "--job-dir", "{job_dir}", "--fps", "12"], params)
    assert not cli_accepts(["video-studio", "anim", "cast", "--job-dir", "{job_dir}", "--tenant", "t"], params)


def test_every_placeholder_in_an_argv_is_a_param_or_the_job_dir(doc: dict) -> None:
    known = set(doc["params"]) | {"job_dir"}
    for stage in doc["stages"]:
        named = {m for word in stage["command"]["argv"] for m in _PLACEHOLDER.findall(word)}
        assert named <= known, stage["id"]
        if stage["command"]["implemented"] and stage["id"] != "publish":
            # A built stage is given every run setting it reads.
            reads = {i["from"].partition(":")[2] for i in stage["inputs"] if i["from"].startswith("param:")}
            assert reads - {"tenant_id"} <= named, stage["id"]


def test_format_fits_the_episode_schema_and_the_renderer(doc: dict) -> None:
    from video_studio.graphics.scene import MAX_DURATION_S, MAX_HEIGHT, MAX_WIDTH

    episode = _load(ROOT / "docs" / "animation-studio" / "episode.schema.json")["properties"]
    fmt = doc["format"]
    assert fmt["fps"] in episode["fps"]["enum"]
    assert doc["params"]["fps"]["default"] == fmt["fps"]
    assert doc["params"]["canvas"]["default"] == fmt["canvas"]
    assert fmt["canvas"]["width"] <= MAX_WIDTH and fmt["canvas"]["height"] <= MAX_HEIGHT
    assert fmt["canvas"]["width"] % 2 == 0 and fmt["canvas"]["height"] % 2 == 0
    # One renderer call per shot: a shot must fit in one SceneSpec even though the episode does not.
    assert fmt["shots"]["max_duration_s"] <= MAX_DURATION_S < fmt["duration_s"]["target"]
    for key in ("duration_s", "words", "speaking_roles"):
        assert fmt[key]["min"] <= fmt[key]["target"] <= fmt[key]["max"], key
    assert doc["params"]["target_duration_s"]["default"] == fmt["duration_s"]["target"]


def test_statuses_advance_in_episode_order_and_people_hold_the_last_gates(doc: dict) -> None:
    episode = _load(ROOT / "docs" / "animation-studio" / "episode.schema.json")["properties"]
    assert [s for s in episode["status"]["enum"] if s != "draft"] == _STATUS_ORDER
    set_by = [(s["gate"]["sets_status"], s["id"]) for s in doc["stages"] if "sets_status" in s["gate"]]
    assert [status for status, _ in set_by] == _STATUS_ORDER
    required = {s["id"] for s in doc["stages"] if s["gate"].get("policy") == "required"}
    assert required == {"rig_build", "approve", "publish"}


def test_every_open_risk_names_a_stage(doc: dict) -> None:
    ids = {s["id"] for s in doc["stages"]}
    assert [r["id"] for r in doc["open_risks"] if r["stage"] not in ids] == []
    assert {s["id"] for s in doc["stages"] if s["risk"] == "high"} <= {r["stage"] for r in doc["open_risks"]}
