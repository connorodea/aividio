import pytest

from video_studio.resolve_timeline_plan import CreateTimelinePlan


def test_plan_emits_scoped_timeline_intent_and_stable_fingerprint():
    plan = CreateTimelinePlan("project_42", "First cut", ("clip_1", "clip_2", "clip_1"))
    assert plan.request() == {
        "tool": "media_pool",
        "arguments": {
            "action": "create_timeline_from_clips",
            "params": {
                "name": "First cut",
                "clip_ids": ["clip_1", "clip_2", "clip_1"],
                "if_exists": "fail",
            },
        },
    }
    same = CreateTimelinePlan("project_42", "First cut", ("clip_1", "clip_2", "clip_1"))
    other = CreateTimelinePlan("project_43", "First cut", ("clip_1", "clip_2", "clip_1"))
    assert plan.fingerprint() == same.fingerprint()
    assert plan.fingerprint() != other.fingerprint()


@pytest.mark.parametrize(
    "project,name,clips",
    [
        ("../project", "Cut", ("clip",)),
        ("project", "", ("clip",)),
        ("project", "cut\nother", ("clip",)),
        ("project", "cut\ud800", ("clip",)),
        ("project", "Cut", ()),
        ("project", "Cut", ("../file",)),
        ("project", "Cut", ["clip"]),
        ("project", "Cut", ("clip",) * 1001),
    ],
)
def test_plan_rejects_invalid_identifiers_and_bounds(project, name, clips):
    with pytest.raises(ValueError):
        CreateTimelinePlan(project, name, clips)


def test_fingerprint_preserves_clip_order():
    first = CreateTimelinePlan("project", "Cut", ("clip_1", "clip_2"))
    second = CreateTimelinePlan("project", "Cut", ("clip_2", "clip_1"))
    assert first.fingerprint() != second.fingerprint()


def test_recovery_record_round_trips_without_changing_intent():
    plan = CreateTimelinePlan("project", "Café 🎬", ("clip_1", "clip_2"))
    restored = CreateTimelinePlan.from_recovery_record(plan.recovery_record())
    assert restored == plan
    assert restored.fingerprint() == plan.fingerprint()


@pytest.mark.parametrize(
    "field,value",
    [
        ("type", "resolve.create_timeline.v2"),
        ("project_id", "other"),
        ("name", "Other"),
        ("clip_ids", ["clip_2"]),
        ("clip_ids", "clip_1"),
        ("fingerprint", "invalid"),
        ("unexpected", "value"),
    ],
)
def test_recovery_record_rejects_tampered_or_unrecognized_intent(field, value):
    record = CreateTimelinePlan("project", "Cut", ("clip_1",)).recovery_record()
    record[field] = value
    with pytest.raises(ValueError):
        CreateTimelinePlan.from_recovery_record(record)
