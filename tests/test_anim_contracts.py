"""The plan-stage models agree with their JSON Schemas in both directions (VS-14-004): what a schema accepts the
model accepts, what a schema refuses the model refuses, and what a model writes the schema accepts. The numbers
repeated in src (format, retries, action list) are the ones in the pipeline JSON."""

import copy
import importlib.util
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

from video_studio.anim import contracts
from video_studio.anim.contracts import (
    ACTION_PRIMITIVES,
    EMOTIONS,
    FORMAT,
    MOUTH_SHAPES,
    RETRIES,
    SHOT_TYPES,
    Approval,
    BackgroundManifest,
    Brief,
    Cast,
    Claims,
    DialogueScript,
    Episode,
    Format,
    Timing,
    ValidationReport,
    VoiceManifest,
    episode_problems,
)
from video_studio.illustrate.character import default_sheet

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "docs" / "animation-studio"
CONTRACTS = json.loads((KIT / "pipeline" / "contracts.schema.json").read_text(encoding="utf-8"))
EPISODE_SCHEMA = json.loads((KIT / "episode.schema.json").read_text(encoding="utf-8"))
PIPELINE = json.loads((KIT / "pipeline" / "character_explainer.pipeline.json").read_text(encoding="utf-8"))


def load_verify_kit():
    spec = importlib.util.spec_from_file_location("anim_verify_kit", KIT / "verify_kit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VERIFY_KIT = load_verify_kit()


def schema_for(name: str) -> dict:
    """A stand-alone schema for one contract: the $defs entry, with the shared $defs it refers to."""
    if name == "episode":
        return EPISODE_SCHEMA
    return {"$schema": CONTRACTS["$schema"], "$ref": f"#/$defs/{name}", "$defs": CONTRACTS["$defs"]}


def schema_errors(name: str, doc: dict) -> list[str]:
    return [e.message for e in Draft202012Validator(schema_for(name)).iter_errors(doc)]


def model_ok(model: type[BaseModel], doc: dict) -> bool:
    try:
        model.model_validate(doc)
    except ValidationError:
        return False
    return True


BRIEF = {
    "topic": "How a toilet flushes",
    "audience": "curious adults and teens",
    "goal": "The viewer can say why the bowl empties",
    "tone": "dry and playful",
    "length_s": 150,
    "key_message": "A siphon, not a pump, empties the bowl",
    "process_steps": ["The handle lifts the flapper", "Tank water falls into the bowl", "The siphon pulls it out"],
}
CLAIMS = {
    "claims": [
        {
            "id": "c1",
            "text": "A siphon empties the bowl once water passes the bend of the trapway.",
            "source_url": "https://example.org/siphon",
            "checked": True,
        }
    ]
}
CAST = {
    "show_id": "default_show",
    "characters": [
        {
            "id": "flap",
            "name": "Flap",
            "stands_for": "the flapper valve",
            "personality": "tired gatekeeper",
            "design": "A round red rubber disc with heavy eyelids and a chain for a tie.",
            "voice_profile_id": "flap_voice_tbd",
            "is_new": True,
        },
        {
            "id": "bend",
            "name": "Bend",
            "stands_for": "the trapway",
            "personality": "smug know-it-all",
            "design": "A white S-shaped pipe with a monocle and a thin moustache.",
            "voice_profile_id": "bend_voice_tbd",
            "is_new": True,
        },
    ],
    "locations": [{"id": "tank", "description": "Inside the tank, above the water line.", "is_new": True}],
}
DOODLE_SHEET = default_sheet().model_dump(mode="json")
SCRIPT = {
    "title": "The Flush",
    "word_count": 9,
    "scenes": [
        {
            "id": "sc1",
            "location_id": "tank",
            "purpose": "The handle moves and Flap wakes up",
            "lines": [
                {"line_id": "l1", "speaker_id": "flap", "text": "Not again.", "emotion": "dry", "claims": []},
                {
                    "line_id": "l2",
                    "speaker_id": "bend",
                    "text": "I do the real work.",
                    "emotion": "joyful",
                    "claims": ["c1"],
                    "stage_direction": "polishes monocle",
                },
            ],
        },
        {"id": "sc2", "location_id": "tank", "purpose": "The tank refills", "lines": []},
    ],
}
EPISODE = json.loads((KIT / "episode.example.json").read_text(encoding="utf-8"))
ZERO_SHA = "0" * 64
VOICE_MANIFEST = {
    "sample_rate_hz": 22050,
    "lines": [
        {
            "line_id": "l1",
            "speaker_id": "flap",
            "voice_profile_id": "en-us+f1",
            "provider": "espeak",
            "wav": {"path": "voice/l1.wav", "sha256": ZERO_SHA},
            "duration_ms": 1120,
        }
    ],
}
TIMING = {
    "fps": 24,
    "lines": [
        {
            "line_id": "l1",
            "start_frame": 0,
            "duration_frames": 27,
            "words": [
                {"word": "Not", "start_ms": 0, "end_ms": 400},
                {"word": "again", "start_ms": 420, "end_ms": 1000},
            ],
            "visemes": [{"frame": 0, "shape": "B"}, {"frame": 4, "shape": "E"}, {"frame": 12, "shape": "D"}],
        }
    ],
}
BACKGROUND_MANIFEST = {
    "location_id": "tank",
    "image": {"path": "background.png", "sha256": ZERO_SHA},
    "width": 1920,
    "height": 1080,
    "provider": "procedural",
    "rights": {"basis": "original", "record_id": "bg-tank-1", "human_checked": False},
}
APPROVAL = {
    "gate": "rig_build",
    "decision": "approved",
    "reviewer_id": "connor",
    "subject_sha256": ZERO_SHA,
    "decided_at": "2026-12-12T15:00:00Z",
}
VALIDATION_REPORT = {
    "ok": True,
    "episode_sha256": ZERO_SHA,
    "errors": [],
}
VALID = {
    "brief": (Brief, BRIEF),
    "claims": (Claims, CLAIMS),
    "cast": (Cast, CAST),
    "dialogue_script": (DialogueScript, SCRIPT),
    "episode": (Episode, EPISODE),
    "voice_manifest": (VoiceManifest, VOICE_MANIFEST),
    "timing": (Timing, TIMING),
    "background_manifest": (BackgroundManifest, BACKGROUND_MANIFEST),
    "approval": (Approval, APPROVAL),
    "validation_report": (ValidationReport, VALIDATION_REPORT),
}


def edit(doc: dict, path: tuple, value: object = "<delete>") -> dict:
    """A copy of `doc` with the value at `path` replaced, or deleted when no value is given."""
    out = copy.deepcopy(doc)
    node = out
    for key in path[:-1]:
        node = node[key]
    if value == "<delete>":
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return out


# One entry per rule a schema states: (contract, path, bad value). A missing value deletes the key.
INVALID = [
    ("brief", ("topic",), "ab"),
    ("brief", ("length_s",), 29),
    ("brief", ("length_s",), 301),
    ("brief", ("length_s",), "150"),
    ("brief", ("process_steps",), ["one step", "two steps"]),
    ("brief", ("process_steps",), [f"step number {i}" for i in range(13)]),
    ("brief", ("process_steps", 0), "x"),
    ("brief", ("goal",), "<delete>"),
    ("brief", ("extra",), "not allowed"),
    ("claims", ("claims",), []),
    ("claims", ("claims", 0, "source_url"), "http://example.org/siphon"),
    ("claims", ("claims", 0, "id"), "C1"),
    ("claims", ("claims", 0, "text"), "tiny"),
    ("claims", ("claims", 0, "checked"), "yes"),
    ("claims", ("claims", 0, "checked"), "<delete>"),
    ("claims", ("claims", 0, "note"), "not allowed"),
    ("cast", ("show_id",), "Default Show"),
    ("cast", ("characters",), CAST["characters"][:1]),
    ("cast", ("characters",), CAST["characters"] * 6),
    ("cast", ("characters", 0, "design"), "too short"),
    ("cast", ("characters", 0, "is_new"), 1),
    ("cast", ("characters", 0, "voice_profile_id"), "v"),
    ("cast", ("characters", 1, "stands_for"), "<delete>"),
    ("cast", ("locations",), []),
    ("cast", ("locations", 0, "description"), "a tank"),
    ("cast", ("locations", 0, "is_new"), "<delete>"),
    ("cast", ("doodle_sheet",), {**DOODLE_SHEET, "heads": ["head-missing"]}),
    ("cast", ("doodle_sheet",), {**DOODLE_SHEET, "bodies": ["head-neutral"]}),
    ("cast", ("doodle_sheet",), {**DOODLE_SHEET, "props": ["prop-missing"]}),
    ("cast", ("doodle_sheet",), {**DOODLE_SHEET, "accent": "#010203"}),
    ("cast", ("doodle_sheet",), {**DOODLE_SHEET, "stroke_width": {"min": 0, "max": 8}}),
    ("dialogue_script", ("title",), ""),
    ("dialogue_script", ("title",), "t" * 121),
    ("dialogue_script", ("word_count",), 0),
    ("dialogue_script", ("word_count",), "<delete>"),
    ("dialogue_script", ("scenes",), SCRIPT["scenes"][:1]),
    ("dialogue_script", ("scenes", 0, "purpose"), "why"),
    ("dialogue_script", ("scenes", 0, "location_id"), "The Tank"),
    ("dialogue_script", ("scenes", 0, "lines", 0, "emotion"), "sleepy"),
    ("dialogue_script", ("scenes", 0, "lines", 0, "text"), ""),
    ("dialogue_script", ("scenes", 0, "lines", 0, "text"), "w" * 701),
    ("dialogue_script", ("scenes", 0, "lines", 0, "claims"), "<delete>"),
    ("dialogue_script", ("scenes", 0, "lines", 0, "claims"), ["Bad Id"]),
    ("dialogue_script", ("scenes", 0, "lines", 1, "stage_direction"), None),
    ("dialogue_script", ("scenes", 0, "lines", 0, "beat"), "b1"),
    ("episode", ("schema_version",), "2.0.0"),
    ("episode", ("status",), "done"),
    ("episode", ("fps",), 12),
    ("episode", ("language",), "english"),
    ("episode", ("canvas", "width"), 100),
    ("episode", ("duration_frames",), 10),
    ("episode", ("title",), "ab"),
    ("episode", ("assets",), []),
    ("episode", ("assets", 0, "kind"), "video"),
    ("episode", ("assets", 0, "rights", "basis"), "borrowed"),
    ("episode", ("assets", 0, "content_hash_sha256"), "abc"),
    ("episode", ("characters", 0, "rig_asset_id"), "<delete>"),
    ("episode", ("characters", 0, "description"), None),
    ("episode", ("shots", 0, "camera", "shot_type"), "aerial"),
    ("episode", ("shots", 0, "camera", "zoom_end"), 9),
    ("episode", ("shots", 0, "actions", 0, "primitive"), "dance"),
    ("episode", ("shots", 0, "actions", 0, "duration_frames"), 0),
    ("episode", ("shots", 0, "actions", 0, "params"), {"target": ["a", "b"]}),
    ("episode", ("shots", 0, "dialogue", 0, "audio_ref"), "<delete>"),
    ("episode", ("shots", 0, "dialogue", 0, "emotion"), "sleepy"),
    ("episode", ("shots", 0, "characters_present"), ["rhea", "rhea"]),
    ("episode", ("shots", 0, "story_purpose"), "why"),
    ("episode", ("shots", 0, "sounds"), "<delete>"),
    ("episode", ("publication", "audience"), "everyone"),
    ("episode", ("publication", "human_release_approved"), "no"),
    ("episode", ("publication", "tags"), ["t"] * 21),
    ("episode", ("unknown_key",), 1),
    ("voice_manifest", ("sample_rate_hz",), 8000),
    ("voice_manifest", ("lines",), []),
    ("voice_manifest", ("lines", 0, "duration_ms"), 0),
    ("voice_manifest", ("lines", 0, "wav", "sha256"), "short"),
    ("voice_manifest", ("lines", 0, "cost_usd"), -1),
    ("timing", ("fps",), 12),
    ("timing", ("lines", 0, "duration_frames"), 0),
    ("timing", ("lines", 0, "visemes", 0, "shape"), "Z"),
    ("timing", ("lines", 0, "words", 0, "start_ms"), -5),
    ("background_manifest", ("width",), 100),
    ("background_manifest", ("height",), 100),
    ("background_manifest", ("rights", "basis"), "stolen"),
    ("approval", ("decision",), "maybe"),
    ("approval", ("reviewer_id",), ""),
    ("approval", ("subject_sha256",), "not-a-hash"),
    ("validation_report", ("ok",), "yes"),
    ("validation_report", ("episode_sha256",), "bad"),
    ("validation_report", ("errors",), "not a list"),
]


@pytest.mark.parametrize("name", sorted(VALID))
def test_a_valid_document_passes_the_schema_and_the_model(name: str) -> None:
    model, doc = VALID[name]
    assert schema_errors(name, doc) == []
    assert model_ok(model, doc)


@pytest.mark.parametrize("name", sorted(VALID))
def test_what_the_model_writes_passes_the_schema_and_is_the_same_document(name: str) -> None:
    model, doc = VALID[name]
    written = model.model_validate(doc).to_contract()
    assert schema_errors(name, written) == []
    assert written == doc


@pytest.mark.parametrize("sheet", [None, {**DOODLE_SHEET, "glasses": True, "props": ["prop-paper"]}])
def test_cast_doodle_sheet_round_trips(sheet):
    doc = {**CAST, "doodle_sheet": sheet}
    assert schema_errors("cast", doc) == []
    assert Cast.model_validate(doc).to_contract() == doc
    assert Cast.model_validate_json(json.dumps(doc)).to_contract() == doc


@pytest.mark.parametrize(("name", "path", "value"), INVALID, ids=lambda v: str(v)[:40])
def test_an_invalid_document_fails_the_schema_and_the_model(name: str, path: tuple, value: object) -> None:
    model, doc = VALID[name]
    bad = edit(doc, path, value)
    assert schema_errors(name, bad) != [], "the schema accepts this document"
    assert not model_ok(model, bad), "the model accepts this document"


def test_every_contract_has_negative_cases() -> None:
    assert {name for name, _, _ in INVALID} == set(VALID)


def _field_names(schema: dict) -> tuple[set[str], set[str]]:
    return set(schema["properties"]), set(schema.get("required", []))


def _walk(model: type[BaseModel], schema: dict, where: str, defs: dict) -> list[str]:
    """Every difference in property names and required keys between a model and its schema, at every depth."""
    while "$ref" in schema:
        schema = defs[schema["$ref"].rsplit("/", 1)[1]]
    out = []
    names, required = _field_names(schema)
    fields = model.model_fields
    if set(fields) != names:
        out.append(f"{where}: model has {sorted(fields)}, schema has {sorted(names)}")
    model_required = {n for n, f in fields.items() if f.is_required()}
    if model_required != required:
        out.append(f"{where}: model requires {sorted(model_required)}, schema requires {sorted(required)}")
    for name, field in fields.items():
        sub = schema["properties"].get(name, {})
        if "anyOf" in sub:
            non_null = [option for option in sub["anyOf"] if option.get("type") != "null"]
            if len(non_null) == 1:
                sub = non_null[0]
        while "$ref" in sub:
            sub = defs[sub["$ref"].rsplit("/", 1)[1]]
        if sub.get("type") == "array":
            sub = sub["items"]
            while "$ref" in sub:
                sub = defs[sub["$ref"].rsplit("/", 1)[1]]
        if sub.get("type") != "object" or "properties" not in sub:
            continue
        nested = [a for a in _annotation_models(field.annotation) if isinstance(a, type) and issubclass(a, BaseModel)]
        assert len(nested) == 1, f"{where}/{name}"
        out += _walk(nested[0], sub, f"{where}/{name}", defs)
    return out


def _annotation_models(annotation: object) -> list[object]:
    args = getattr(annotation, "__args__", ())
    return [annotation] if not args else [m for a in args for m in _annotation_models(a)]


@pytest.mark.parametrize("name", sorted(VALID))
def test_model_and_schema_name_the_same_keys_at_every_depth(name: str) -> None:
    model, _ = VALID[name]
    if name == "episode":
        assert _walk(model, EPISODE_SCHEMA, name, EPISODE_SCHEMA["$defs"]) == []
    else:
        assert _walk(model, CONTRACTS["$defs"][name], name, CONTRACTS["$defs"]) == []


def test_enums_repeated_in_src_are_the_schema_enums() -> None:
    defs = EPISODE_SCHEMA["$defs"]
    assert list(ACTION_PRIMITIVES) == defs["action"]["properties"]["primitive"]["enum"]
    assert list(SHOT_TYPES) == defs["camera"]["properties"]["shot_type"]["enum"]
    assert list(EMOTIONS) == defs["dialogue"]["properties"]["emotion"]["enum"]
    line = CONTRACTS["$defs"]["dialogue_script"]["properties"]["scenes"]["items"]["properties"]["lines"]["items"]
    assert list(EMOTIONS) == line["properties"]["emotion"]["enum"]
    viseme = CONTRACTS["$defs"]["timing"]["properties"]["lines"]["items"]["properties"]["visemes"]["items"]
    assert list(MOUTH_SHAPES) == viseme["properties"]["shape"]["enum"]


def test_format_and_retries_repeated_in_src_are_the_pipeline_numbers() -> None:
    assert Format.model_validate(PIPELINE["format"]) == FORMAT
    stages = {s["id"]: s for s in PIPELINE["stages"]}
    assert RETRIES == {name: stages[name]["retries"]["max"] for name in RETRIES}
    assert set(RETRIES) == {"brief", "research", "cast", "script", "shotplan"}
    params = PIPELINE["params"]
    assert contracts.DEFAULT_AUDIENCE == params["audience"]["default"]
    assert contracts.DEFAULT_SHOW_ID == params["show_id"]["default"]
    assert contracts.DEFAULT_LANGUAGE == params["language"]["default"]


# --- episode_problems lists what verify_episode_references refuses ------------------------------------------------

BROKEN_EPISODES = [
    (("characters", 0, "rig_asset_id"), "office_bg", "is not a rig"),
    (("characters", 0, "rig_asset_id"), "no_such_rig", "is missing"),
    (("shots", 0, "background_asset_id"), "rhea_rig", "is not a background"),
    (("shots", 0, "characters_present"), ["rhea"], "is not in the shot"),
    (("shots", 0, "characters_present"), ["rhea", "staple", "ghost"], "is not in the episode"),
    (("shots", 1, "start_frame"), 310, "the shot before it ends"),
    (("shots", 0, "actions", 0, "start_frame"), 290, "is outside the shot"),
    (("shots", 0, "dialogue", 0, "duration_frames"), 9000, "is outside the shot"),
    (("shots", 0, "prop_asset_ids"), ["office_bg"], "is not a prop"),
    (("duration_frames",), 1900, "but the episode has 1900 frames"),
    (("publication", "human_release_approved"), True, "the release is approved"),
    (("status",), "rendered", "were not checked by a person"),
]


def test_the_example_episode_has_no_problems() -> None:
    assert episode_problems(Episode.model_validate(EPISODE)) == []
    VERIFY_KIT.verify_episode_references(EPISODE)


@pytest.mark.parametrize(("path", "value", "expected"), BROKEN_EPISODES, ids=lambda v: str(v)[:40])
def test_a_broken_reference_is_listed_and_the_kit_refuses_it_too(path: tuple, value: object, expected: str) -> None:
    bad = edit(EPISODE, path, value)
    found = episode_problems(Episode.model_validate(bad))
    assert any(expected in p for p in found), found
    with pytest.raises(VERIFY_KIT.ContractError):
        VERIFY_KIT.verify_episode_references(bad)


def test_every_problem_is_listed_not_only_the_first() -> None:
    bad = edit(edit(EPISODE, ("shots", 0, "background_asset_id"), "rhea_rig"), ("duration_frames",), 1900)
    found = episode_problems(Episode.model_validate(bad))
    assert len(found) >= 2
