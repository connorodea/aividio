"""The agent covers the API's create and edit surface, or says why not (docs/agent/EDIT-SURFACE.md), and a trace shows
every way a tool call can end. Real Postgres and renders; the real SDK on a scripted transport."""

import re
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from tests.test_agent import (  # noqa: F401
    _call,
    _conversation,
    _data,
    _finished_job,
    _probe,
    _say,
    agent_on,
    model,
    text,
    tool_use,
)
from tests.test_agent_permissions import _answer, _modes
from video_studio import api, draft_api
from video_studio.agent import tools
from video_studio.caption_pipeline import CaptionOptions
from video_studio.config import get_settings
from video_studio.db import Batch, Draft, Job, session_scope
from video_studio.edits import EditRequest
from video_studio.storage import job_dir
from video_studio.timeline import Timeline

DOC = Path(__file__).resolve().parents[1] / "docs" / "agent" / "EDIT-SURFACE.md"
_ROW = re.compile(r"^\| `((?:GET|POST|PUT|PATCH|DELETE) [^`]+)` \| ([^|]+) \|\s*([^|]*?)\s*\|$", re.M)


def _documented() -> dict[str, tuple[list[str], str]]:
    return {r: (re.findall(r"`(\w+)`", cell), why.strip()) for r, cell, why in _ROW.findall(DOC.read_text())}


def _params(tool: str) -> set[str]:
    return set(next(t for t in tools.TOOLS if t.name == tool).params.model_fields)


def test_every_route_has_a_tool_or_a_stated_reason():
    live = {
        f"{method.upper()} {path}"
        for path, operations in api.app.openapi()["paths"].items()
        for method in operations
        if path.startswith("/v1/") and not path.startswith("/v1/agent/")
    }
    documented = _documented()
    assert live - set(documented) == set(), "routes missing from docs/agent/EDIT-SURFACE.md"
    assert set(documented) - live == set(), "docs/agent/EDIT-SURFACE.md lists routes that do not exist"
    known = {t.name for t in tools.TOOLS}
    for route, (named, why) in documented.items():
        assert set(named) <= known, route
        assert bool(named) != bool(why), f"{route} needs a tool or a reason, not both or neither"


def test_no_tool_reaches_the_agents_own_controls_or_money():
    names = {t.name for t in tools.TOOLS}
    assert not names & {"set_grants", "set_tool_modes", "create_checkout", "get_webhook_secret", "create_upload"}
    fields = {f for t in tools.TOOLS for f in t.params.model_fields}
    assert not fields & {"tenant_id", "webhook_url", "url", "api_key", "granted_tools", "modes"}


@pytest.mark.parametrize(
    ("request_model", "tool", "left_out"),
    [
        # webhook_url makes the server call out; a source upload and its options are the caption_upload tool.
        (api.JobCreate, "create_job", {"webhook_url", "source_upload_id", "captions"}),
        (draft_api.DraftRender, "render_draft", set()),
        (draft_api.DraftCreate, "create_draft", set()),
        (draft_api.DraftUpdate, "update_draft", set()),
        (CaptionOptions, "caption_upload", set()),
        (EditRequest, "edit_job", set()),
        (api.ExportRequest, "export_job", set()),
    ],
)
def test_a_new_request_option_reaches_the_tool(request_model, tool, left_out):
    assert set(request_model.model_fields) - _params(tool) == left_out


def _output(tenant_id: str, job_id: str) -> Path:
    return job_dir(get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(job_id))


def _caption_pixels(path: Path, seconds: float = 1.0) -> bytes:
    done = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(seconds), "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-vf", "scale=108:192", "-"],
        capture_output=True,
        check=True,
    )  # fmt: skip
    return done.stdout


def test_edit_job_changes_the_look_of_a_real_video(client, make_tenant, agent_on):  # noqa: F811
    tenant_id, _ = make_tenant()
    job_id = _finished_job(tenant_id)
    captions = _data(_call(tenant_id, "get_captions", {"job_id": job_id})[0])
    look = {"font_size": 110, "text_color": "#FFE000", "box_color": "#D00000F0", "y_ratio": 0.4}
    words, is_error = _call(
        tenant_id,
        "edit_job",
        {"job_id": job_id, "captions": [{"index": 0, "text": captions[0]["text"]}], "caption_style": look},
    )
    assert not is_error, words
    child = _data(words)
    assert child["status"] == "succeeded" and child["source_job_id"] == job_id

    folder = _output(tenant_id, child["id"])
    style = Timeline.model_validate_json((folder / "timeline.json").read_text()).caption_style
    assert (style.font_size, style.text_color, style.y_ratio) == (110, "#FFE000", 0.4)
    streams, duration = _probe(folder / "output.mp4")
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert "audio" in streams and duration > 1
    assert (folder / "captions.srt").read_text().strip()
    # The picture changed, not only the record of it.
    assert _caption_pixels(folder / "output.mp4") != _caption_pixels(_output(tenant_id, job_id) / "output.mp4")


@pytest.mark.parametrize("bad", ["red", "#12", "#GGGGGG", "#FFFFFFF"])
def test_a_colour_the_renderer_cannot_draw_is_refused_before_a_job_exists(make_tenant, agent_on, bad):  # noqa: F811
    tenant_id, _ = make_tenant()
    job_id = _finished_job(tenant_id)
    words, is_error = _call(
        tenant_id,
        "edit_job",
        {"job_id": job_id, "captions": [{"index": 0, "text": "New"}], "caption_style": {"text_color": bad}},
    )
    assert is_error and "invalid arguments" in words
    assert bad not in words  # the input is not echoed into stored history
    with session_scope() as db:
        assert len(db.scalars(select(Job).where(Job.tenant_id == uuid.UUID(tenant_id))).all()) == 1


def test_a_bad_colour_is_refused_by_the_api_too(client, make_tenant, agent_on):  # noqa: F811
    tenant_id, h = make_tenant()
    job_id = _finished_job(tenant_id)
    body = {"captions": [{"index": 0, "text": "New"}], "caption_style": {"text_color": "red"}}
    assert client.post(f"/v1/jobs/{job_id}/edits", json=body, headers=h).status_code == 422


def test_an_unknown_look_field_is_refused(make_tenant, agent_on):  # noqa: F811
    tenant_id, _ = make_tenant()
    job_id = _finished_job(tenant_id)
    edit = {"job_id": job_id, "captions": [{"index": 0, "text": "New"}], "caption_style": {"url": "http://x"}}
    words, is_error = _call(tenant_id, "edit_job", edit)
    assert is_error and "invalid arguments" in words


def test_render_draft_passes_the_caption_options_and_makes_a_real_video(make_tenant, agent_on):  # noqa: F811
    tenant_id, _ = make_tenant()
    draft = _data(_call(tenant_id, "create_draft", {"topic": "How tides work", "script": "The moon pulls the sea."})[0])
    words, is_error = _call(
        tenant_id, "render_draft", {"draft_id": draft["id"], "caption_style": "pop", "caption_emoji": True}
    )
    assert not is_error, words
    job = _data(words)
    assert job["status"] == "succeeded"
    with session_scope() as db:
        options = db.get(Job, uuid.UUID(job["id"])).options
    assert options["caption_style"] == "pop" and options["caption_emoji"] is True
    streams, duration = _probe(_output(tenant_id, job["id"]) / "output.mp4")
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert "audio" in streams and duration > 1


def test_delete_draft_needs_a_grant_and_stays_in_the_tenant(make_tenant, agent_on):  # noqa: F811
    tenant_id, _ = make_tenant()
    other, _ = make_tenant()
    draft = _data(_call(tenant_id, "create_draft", {"topic": "How tides work", "script": "The moon pulls the sea."})[0])
    words, is_error = _call(tenant_id, "delete_draft", {"draft_id": draft["id"]})
    assert is_error and "permission" in words
    draft_id = uuid.UUID(draft["id"])
    with session_scope() as db:
        assert db.get(Draft, draft_id) is not None

    run = uuid.UUID(_run_with_grant(other, "delete_draft"))
    words, is_error = tools.execute(
        get_settings(), "delete_draft", {"draft_id": draft["id"]}, uuid.UUID(other), run, "t"
    )
    assert is_error and "404" in words
    with session_scope() as db:
        assert db.get(Draft, draft_id) is not None

    run = uuid.UUID(_run_with_grant(tenant_id, "delete_draft"))
    words, is_error = tools.execute(
        get_settings(), "delete_draft", {"draft_id": draft["id"]}, uuid.UUID(tenant_id), run, "t"
    )
    assert not is_error, words
    with session_scope() as db:
        assert db.get(Draft, draft_id) is None


def _run_with_grant(tenant_id: str, tool: str) -> str:
    from tests.test_agent import _run
    from video_studio.db import AgentConversation, AgentRun

    run_id = _run(tenant_id)
    with session_scope() as db:
        conversation_id = db.get(AgentRun, run_id).conversation_id
        db.get(AgentConversation, conversation_id).granted_tools = [tool]
    return str(run_id)


def test_the_read_tools_stay_in_the_tenant(make_tenant, agent_on):  # noqa: F811
    tenant_id, _ = make_tenant()
    other, _ = make_tenant()
    with session_scope() as db:
        batch = Batch(tenant_id=uuid.UUID(tenant_id), name="Week one", template="bold")
        db.add(batch)
        db.flush()
        batch_id = str(batch.id)
    assert _data(_call(tenant_id, "get_batch", {"batch_id": batch_id})[0])["name"] == "Week one"
    words, is_error = _call(other, "get_batch", {"batch_id": batch_id})
    assert is_error and "404" in words
    words, is_error = _call(other, "get_experiment", {"experiment_id": str(uuid.uuid4())})
    assert is_error and "404" in words
    visuals, is_error = _call(tenant_id, "list_visuals")
    assert not is_error and "default" in _data(visuals)


# Trace: each way a tool call ends is visible, with its result.


def _trace(client, h, conversation) -> list[dict]:
    response = client.get(f"/v1/agent/conversations/{conversation}/trace", headers=h)
    assert response.status_code == 200, response.text
    return response.json()


def _tool_events(run: dict) -> list[dict]:
    return [e for e in run["events"] if e["kind"] == "tool_call"]


def test_trace_shows_a_call_without_a_grant_and_its_refusal(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _conversation(client, h)
    model(tool_use("cancel_job", {"job_id": str(uuid.uuid4())}), text("I need your permission."))
    _say(client, h, conversation, "Stop it")
    [run] = _trace(client, h, conversation)
    [tool] = _tool_events(run)
    assert tool["tool"] == "cancel_job" and tool["outcome"] == "denied" and "permission" in tool["result"]
    assert [e["kind"] for e in run["events"]] == ["model_call", "tool_call", "model_call"]


def test_trace_shows_a_refused_call_with_its_status(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _conversation(client, h)
    model(tool_use("get_job", {"job_id": str(uuid.uuid4())}), text("Not found."))
    _say(client, h, conversation, "How is it?")
    [tool] = _tool_events(_trace(client, h, conversation)[0])
    assert tool["outcome"] == "refused" and tool["status_code"] == 404 and "404" in tool["result"]


def test_trace_shows_an_ask_answered_no(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    model(tool_use("create_job", {"topic": "How tides work"}), text("Fine, I did not."))
    run = _say(client, h, conversation, "Make one")["run"]
    # While it waits, the model call and its cost show and no tool has run.
    [waiting] = _trace(client, h, conversation)
    assert waiting["run"]["status"] == "waiting" and _tool_events(waiting) == []
    assert [e["kind"] for e in waiting["events"]] == ["model_call"] and waiting["events"][0]["charged_usd"] > 0

    assert _answer(client, h, conversation, run["id"], approve=False).status_code == 200
    [done] = _trace(client, h, conversation)
    [tool] = _tool_events(done)
    assert tool["tool"] == "create_job" and tool["outcome"] == "declined" and "said no" in tool["result"]
    assert sum(e["kind"] == "model_call" for e in done["events"]) == 2


def test_trace_shows_an_ask_answered_yes_as_one_job(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    model(tool_use("create_job", {"topic": "How tides work"}), text("Started."))
    run = _say(client, h, conversation, "Make one")["run"]
    assert _answer(client, h, conversation, run["id"]).status_code == 200
    [done] = _trace(client, h, conversation)
    [tool] = _tool_events(done)
    assert tool["outcome"] == "ok" and tool["job_id"] and tool["job_id"] in tool["result"]
