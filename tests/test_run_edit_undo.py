"""Verify a project instruction's receipt against the cut that actually remained."""

import uuid

import pytest

from tests.test_agent import agent_on, model, text, tool_use  # noqa: F401
from tests.test_studio_api import _speech, media_bytes, transcribed  # noqa: F401
from tests.upload_fixtures import needs_ffmpeg
from video_studio.db import StudioProject, session_scope
from video_studio.studio.run_edits import run_changed


@needs_ffmpeg
@pytest.mark.parametrize("initial", ["human", "agent"])
def test_instruction_reports_undo_even_for_a_preexisting_edit(client, make_tenant, model, media_bytes, initial):  # noqa: F811
    owner, headers = make_tenant("undo run")
    project = transcribed(client, headers, media_bytes)
    project_id = project["id"]
    url = "/v1/studio/projects/" + project_id
    ops = [{"op": "remove_fillers"}]
    script = []
    if initial == "human":
        assert client.post(url + "/edits", headers=headers, json={"ops": ops}).status_code == 200
    else:
        script.append(tool_use("edit_transcript", {"project_id": project_id, "ops": ops}, id_="apply"))
    model(*script, tool_use("undo_edit", {"project_id": project_id}, id_="undo"), text("Restored."))
    result = client.post(url + "/instructions", headers=headers, json={"instruction": "Restore the original cut."})
    assert result.status_code == 200, result.text
    receipt = result.json()
    assert len(receipt["edits"]) == 1 and receipt["edits"][0]["undone"]
    assert client.get(url, headers=headers).json()["active_edits"] == 0
    diff = receipt["diff"]
    assert not diff["removed"]
    if initial == "human":
        assert diff["changed_ms"] > 0 and [item["text"] for item in diff["restored"]] == ["um", "uh"]
    else:
        assert diff["changed_ms"] == 0 and not diff["restored"] and not diff["order_changed"]
    with session_scope() as db:
        row = db.get_one(StudioProject, uuid.UUID(project_id))
        assert run_changed(db, uuid.UUID(owner), row, uuid.UUID(receipt["run_id"]))
