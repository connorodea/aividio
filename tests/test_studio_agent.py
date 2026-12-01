# ruff: noqa: F811  (the fixtures are imported, so a test taking them by name looks like a redefinition)
"""The studio through the existing agent: its tools call the studio's own functions, the instructions endpoint runs one
agent turn, and nothing here adds a second agent, session store, cost tracker or permission model."""

import json
import uuid

import pytest
from sqlalchemy import select

from tests.test_agent import _call, _data, _run, agent_on, model, text, tool_use  # noqa: F401
from tests.test_studio_api import WORDS, _speech, media_bytes, transcribed  # noqa: F401
from tests.upload_fixtures import needs_ffmpeg
from video_studio.agent import tools
from video_studio.config import get_settings
from video_studio.db import AgentAction, StudioEdit, session_scope

pytestmark = [pytest.mark.db, needs_ffmpeg]

STUDIO_TOOLS = {
    "list_projects", "get_project", "get_transcript", "edit_transcript", "undo_edit", "list_edits",
    "transcribe_project",
    "render_project", "make_clips", "clean_audio", "revoice_phrase", "make_animated_video", "get_studio_usage",
    "get_studio_capabilities", "delete_project",
}  # fmt: skip


def test_the_studio_tools_are_offered_with_their_limits():
    by_name = {t.name: t for t in tools.TOOLS}
    assert STUDIO_TOOLS <= set(by_name)
    paid = {n for n in STUDIO_TOOLS if by_name[n].paid}
    assert paid == {
        "transcribe_project",
        "render_project",
        "make_clips",
        "clean_audio",
        "revoice_phrase",
        "make_animated_video",
    }
    assert {n for n in STUDIO_TOOLS if by_name[n].needs_grant} == {"delete_project"}
    schema = next(d for d in tools.definitions() if d["name"] == "edit_transcript")["input_schema"]
    assert "ops" in schema["properties"] and "project_id" in schema["properties"]
    assert "tenant_id" not in json.dumps(schema)


def test_transcript_tool_numbers_words_and_pages(client, make_tenant, agent_on, media_bytes):
    tenant_id, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    words, is_error = _call(tenant_id, "get_transcript", {"project_id": p["id"], "max_words": 3})
    assert not is_error, words
    data = _data(words)
    assert data["text"] == "[0]Hello [1]um [2]world." and data["next_from"] == 3 and data["words_total"] == len(WORDS)
    more = _data(_call(tenant_id, "get_transcript", {"project_id": p["id"], "from_word": 3, "max_words": 50})[0])
    assert more["text"].startswith("[3]This") and more["next_from"] is None


def test_agent_edits_are_recorded_as_the_agents_and_can_be_undone(client, make_tenant, agent_on, media_bytes):
    tenant_id, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    words, is_error = _call(
        tenant_id, "edit_transcript", {"project_id": p["id"], "ops": [{"op": "remove_fillers"}], "label": "no fillers"}
    )
    assert not is_error, words
    assert [r["text"] for r in _data(words)["edit"]["diff"]["removed"]] == ["um", "uh"]
    edits = client.get(f"/v1/studio/projects/{p['id']}/edits", headers=h).json()
    assert edits[0]["actor"] == "agent" and edits[0]["label"] == "no fillers"
    undone, is_error = _call(tenant_id, "undo_edit", {"project_id": p["id"]})
    assert not is_error and _data(undone)["project"]["active_edits"] == 0
    listed = _data(_call(tenant_id, "list_edits", {"project_id": p["id"]})[0])
    assert listed[0]["undone"] is True


def test_bad_edit_arguments_come_back_as_an_error_not_a_crash(client, make_tenant, agent_on, media_bytes):
    tenant_id, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    words, is_error = _call(
        tenant_id,
        "edit_transcript",
        {"project_id": p["id"], "ops": [{"op": "delete_words", "from_word": 0, "to_word": 99}]},
    )
    assert is_error and "word 99 does not exist" in words
    words, is_error = _call(tenant_id, "edit_transcript", {"project_id": p["id"], "ops": [{"op": "melt"}]})
    assert is_error
    assert client.get(f"/v1/studio/projects/{p['id']}", headers=h).json()["active_edits"] == 0


def test_tools_cannot_reach_another_tenants_project(client, make_tenant, agent_on, media_bytes):
    _, mine = make_tenant("mine")
    other_id, _ = make_tenant("other")
    p = transcribed(client, mine, media_bytes)
    for name, args in [
        ("get_project", {}),
        ("get_transcript", {}),
        ("edit_transcript", {"ops": [{"op": "reset"}]}),
        ("render_project", {}),
        ("transcribe_project", {}),
    ]:
        words, is_error = _call(other_id, name, {"project_id": p["id"], **args})
        assert is_error and "not found" in words, name
    assert _data(_call(other_id, "list_projects", {})[0]) == []


def test_deleting_a_project_needs_the_users_grant(client, make_tenant, agent_on, media_bytes):
    tenant_id, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    words, is_error = _call(tenant_id, "delete_project", {"project_id": p["id"]})
    assert is_error
    assert client.get(f"/v1/studio/projects/{p['id']}", headers=h).status_code == 200


def test_paid_studio_tools_start_one_job_per_call_and_count_as_paid(client, make_tenant, agent_on, media_bytes):
    tenant_id, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    run_id = _run(tenant_id)
    args = {"project_id": p["id"]}
    first = tools.execute(get_settings(), "transcribe_project", args, uuid.UUID(tenant_id), run_id, "same-call")
    again = tools.execute(get_settings(), "transcribe_project", args, uuid.UUID(tenant_id), run_id, "same-call")
    assert _data(first[0])["id"] == _data(again[0])["id"]  # a retried tool call is one job
    with session_scope() as db:
        rows = db.scalars(
            select(AgentAction).where(AgentAction.run_id == run_id, AgentAction.tool == "transcribe_project")
        ).all()
    assert len(rows) == 2 and not tools.is_paid("get_transcript") and tools.is_paid("transcribe_project")


def test_instruction_runs_one_agent_turn_and_returns_what_changed(client, make_tenant, model, media_bytes):
    tenant_id, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    script = model(
        tool_use("get_transcript", {"project_id": p["id"]}, id_="toolu_a"),
        tool_use(
            "edit_transcript",
            {"project_id": p["id"], "ops": [{"op": "remove_fillers"}], "label": "tighten"},
            id_="toolu_b",
        ),
        text("I cut the two filler words."),
    )
    r = client.post(f"/v1/studio/projects/{p['id']}/instructions", json={"instruction": "tighten the intro"}, headers=h)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["reply"] == "I cut the two filler words." and out["status"] == "succeeded"
    assert [e["actor"] for e in out["edits"]] == ["agent"] and out["edits"][0]["label"] == "tighten"
    assert [x["text"] for x in out["diff"]["removed"]] == ["um", "uh"] and out["diff"]["changed_ms"] < 0
    assert p["id"] in script.requests[0]["messages"][0]["content"][0]["text"] and "tighten the intro" in json.dumps(
        script.requests[0]
    )
    # It is an ordinary conversation of the existing agent: listed, costed and traced the usual way.
    convo = client.get(f"/v1/agent/conversations/{out['conversation_id']}", headers=h).json()
    assert convo["messages"][0]["role"] == "user"
    assert client.get("/v1/agent/costs", headers=h).status_code == 200
    # And it is undoable like any edit.
    assert client.post(f"/v1/studio/projects/{p['id']}/edits/undo", headers=h).status_code == 200
    with session_scope() as db:
        assert db.scalar(select(StudioEdit.undone_at).where(StudioEdit.project_id == uuid.UUID(p["id"]))) is not None


def test_concurrent_work_is_excluded_from_an_instruction_receipt(client, make_tenant, model, media_bytes, monkeypatch):
    from video_studio import agent_api
    from video_studio.db import Job

    tenant_id, headers = make_tenant("shared project")
    project_id = transcribed(client, headers, media_bytes)["id"]
    model(text("No edits requested."))
    send = agent_api.send_message

    def during_request(*args, **kwargs):
        # Simulate a second conversation editing this same project while the first model is thinking.
        _, failed = _call(
            tenant_id,
            "edit_transcript",
            {
                "project_id": project_id,
                "ops": [{"op": "remove_fillers"}],
                "label": "Another editor",
            },
        )
        assert not failed
        with session_scope() as db:
            db.add(
                Job(
                    tenant_id=uuid.UUID(tenant_id),
                    kind="studio_render",
                    topic="Concurrent render",
                    options={"project_id": project_id},
                )
            )
        return send(*args, **kwargs)

    monkeypatch.setattr(agent_api, "send_message", during_request)
    r = client.post(
        f"/v1/studio/projects/{project_id}/instructions", headers=headers, json={"instruction": "Inspect the cut."}
    )
    assert r.status_code == 200, r.text
    receipt = r.json()
    assert receipt["edits"] == [] and receipt["jobs"] == [] and receipt["diff"] is None
    with session_scope() as db:
        edit = db.scalar(select(StudioEdit).where(StudioEdit.project_id == uuid.UUID(project_id)))
        assert edit.label == "Another editor" and edit.agent_run_id is not None
        assert str(edit.agent_run_id) != receipt["run_id"]


def test_instruction_with_the_agent_off_is_a_clear_refusal(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    r = client.post(f"/v1/studio/projects/{p['id']}/instructions", json={"instruction": "cut the intro"}, headers=h)
    assert r.status_code == 503


def test_instruction_for_another_tenants_project_is_a_404(client, make_tenant, model, media_bytes):
    _, mine = make_tenant("mine")
    _, theirs = make_tenant("theirs")
    p = transcribed(client, mine, media_bytes)
    r = client.post(f"/v1/studio/projects/{p['id']}/instructions", json={"instruction": "cut it"}, headers=theirs)
    assert r.status_code == 404


def test_instruction_can_end_with_a_render_and_lists_the_job(client, make_tenant, model, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    script = model(
        tool_use("edit_transcript", {"project_id": p["id"], "ops": [{"op": "remove_fillers"}]}, id_="toolu_a"),
        tool_use("render_project", {"project_id": p["id"]}, id_="toolu_b"),
        text("Cut and rendered."),
    )
    body = {"instruction": "remove the ums and give me the video", "render": True}
    out = client.post(f"/v1/studio/projects/{p['id']}/instructions", json=body, headers=h).json()
    assert out["status"] == "succeeded" and len(out["edits"]) == 1 and len(out["jobs"]) == 1
    assert "render_project" in script.requests[0]["messages"][0]["content"][0]["text"]
    job = client.get(f"/v1/jobs/{out['jobs'][0]}", headers=h).json()
    assert job["kind"] == "studio_render" and job["status"] == "succeeded", job["error"]
    assert job["options"]["project_id"] == p["id"]
