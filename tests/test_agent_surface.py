"""The agent covers the API's create and edit surface, or says why not (docs/agent/EDIT-SURFACE.md), and a trace shows
every way a tool call can end. Real Postgres and renders; the real SDK on a scripted transport."""

import hashlib
import json
import re
import subprocess
import uuid
from array import array
from pathlib import Path

import pytest
from sqlalchemy import select

from tests.test_agent import (  # noqa: F401
    _call,
    _conversation,
    _data,
    _finished_job,
    _probe,
    _results,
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
    assert not fields & {"tenant_id", "webhook_url", "webhook_events", "url", "api_key", "granted_tools", "modes"}


@pytest.mark.parametrize(
    ("request_model", "tool", "left_out"),
    [
        # Webhook delivery and multimodal source (which can fetch network URLs) stay with the user;
        # a source upload and its options are the caption_upload tool.
        (api.JobCreate, "create_job", {"webhook_url", "webhook_events", "source_upload_id", "captions", "source"}),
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


@pytest.mark.render
def test_creative_batches_match_rest_and_count_each_agent_variant(
    client,
    make_tenant,
    data_dir,
    chromium,
    model,  # noqa: F811
    monkeypatch,
):
    from tests.test_creative_motion_worker import _upload_tone
    from tests.test_creative_render_api import charge_count, publish
    from video_studio.db import JobStatus
    from video_studio.jobs import execute

    tenant, owner = make_tenant()
    _, other = make_tenant()
    ref = publish(client, owner, portrait=True)
    with session_scope() as db:
        audio_id, digest = _upload_tone(db, data_dir, uuid.UUID(tenant), 440)
    dispatch = []
    monkeypatch.setattr("video_studio.worker.enqueue", dispatch.append)
    url = "/v1/creative/batches"
    body = {
        "name": "Three cards",
        "render": ref
        | {
            "format": "mp4",
            "audio": [{"asset_id": audio_id, "asset_sha256": digest, "start_frame": 2, "end_frame": 10}],
        },
        "data_format": "csv",
        "data": "headline\nOne\nTwo\nThree\n",
        "bindings": ["headline=headline"],
    }
    name = "submit_creative_batch"
    args = {"request": body, "idempotency_key": "creative-agent-variants"}
    conversation = _conversation(client, owner)
    model(tool_use(name, {"request": body | {"data": body["data"] + "Four\n"}}), text())
    _say(client, owner, conversation)
    assert dispatch == []
    _modes(client, owner, conversation, **{name: "ask"})
    model(tool_use(name, args, id_="toolu_decline"), text())
    run = _say(client, owner, conversation)["run"]
    assert run["status"] == "waiting"
    assert _answer(client, owner, conversation, run["id"], approve=False).status_code == 200
    assert dispatch == []

    approved = model(tool_use(name, args, id_="toolu_submit"), text())
    run = _say(client, owner, conversation)["run"]
    assert _answer(client, owner, conversation, run["id"]).status_code == 200
    [result] = _results(approved.requests[-1])
    assert not result["is_error"]
    receipt = json.loads(result["content"])["untrusted_data"]
    ids = [row["job_id"] for row in receipt["rows"]]
    assert list(map(str, dispatch)) == ids and len(ids) == 3
    trace = _tool_events(_trace(client, owner, conversation)[0])[0]
    assert trace["batch_id"] == receipt["id"] and trace["outcome"] == "ok"
    assert "https://" not in result["content"] and "/v1/media/" not in result["content"]
    assert client.get(f"{url}/{receipt['id']}", headers=other).status_code == 404

    retry = client.post(url, json=body, headers={**owner, "Idempotency-Key": args["idempotency_key"]})
    assert retry.json()["id"] == receipt["id"] and len(dispatch) == 3
    direct = client.post(url, json=body, headers={**owner, "Idempotency-Key": "creative-direct-variants"})
    assert direct.status_code == 202 and len(dispatch) == 6
    rest_ids = [row["job"]["id"] for row in direct.json()["rows"]]
    settings = get_settings()
    # The test title sits in this crop. Threshold the rendered glyphs so H.264
    # encoder differences outside the title cannot masquerade as different text.
    title_mask = bytes(int(value >= 180) for value in range(256))

    def render(ids):
        decoded = []
        for job_id in ids:
            assert execute(uuid.UUID(job_id), settings, None, True) == JobStatus.SUCCEEDED
            assert charge_count(job_id) == 1
            job_url = f"/v1/jobs/{job_id}"
            result = client.get(job_url, headers=owner).json()["result"]
            link = client.get(job_url + "/files", headers=owner).json()["files"]["output.mp4"]
            media = client.get(link)
            assert media.status_code == 200 and hashlib.sha256(media.content).hexdigest() == result["sha256"]
            assert (result["width"], result["height"], result["duration_ms"]) == (1080, 1920, 1000)
            command = ["ffmpeg", "-v", "error", "-xerror", "-i", "pipe:0"]
            frames = subprocess.check_output(
                [*command, "-map", "0:v:0", "-vf", "crop=128:80:0:0,format=gray", "-f", "rawvideo", "pipe:1"],
                input=media.content,
            )
            # AAC decoders can return padded samples after the declared timeline.
            audio = subprocess.check_output(
                [
                    *command,
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    "48000",
                    "-t",
                    str(result["duration_ms"] / 1000),
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                input=media.content,
            )
            assert len(frames) == 128 * 80 * 12
            text_mask = frames.translate(title_mask)
            assert all(any(text_mask[start : start + 128 * 80]) for start in range(0, len(text_mask), 128 * 80))
            samples = array("h", audio)
            assert len(samples) == 48000
            assert max(map(abs, samples[2000:5500])) < 10
            assert max(map(abs, samples[14000:33000])) > 1000
            assert max(map(abs, samples[43000:46000])) < 10
            decoded.append((text_mask, audio))
        return decoded

    variants = render(ids)
    assert variants == render(rest_ids) and len(set(variants)) == 3
    summary = client.get("/v1/agent/costs", headers=owner).json()["provider"]
    assert summary["jobs"] == 6 and summary["agent_jobs"] == 3
    script = model(
        tool_use("list_creative_batches", {"before": direct.json()["created_at"], "limit": 1}, id_="batch-page"),
        text(),
    )
    _say(client, owner, conversation, "Show the batch before the last one.")
    [page] = _results(script.requests[-1])
    [prior] = json.loads(page["content"])["untrusted_data"]
    assert prior["id"] == receipt["id"]


def test_creative_catalog_and_render_estimate_are_private_read_only_tools(client, make_tenant, model, monkeypatch):  # noqa: F811
    from tests.test_creative_element_api import ELEMENTS, manifest

    _, owner = make_tenant()
    _, other = make_tenant()
    dispatch = []
    monkeypatch.setattr("video_studio.worker.enqueue", dispatch.append)
    entry = manifest() | {"source_url": "https://studio.example/v1/media/private-token"}
    assert client.post(ELEMENTS, json=entry, headers=owner).status_code == 201
    library_id = entry["library_id"]
    ref = {"library_id": library_id, "reference": entry["reference"]}
    request = ref | {"format": "png"}
    path = "/v1/creative/renders/estimate"
    estimate = client.post(path, json=request, headers=owner)
    assert estimate.status_code == 200, estimate.text
    assert estimate.json()["frame_count"] == 1 and estimate.json()["duration_ms"] == 0
    assert client.post(path, json=request, headers=other).status_code == 404
    bad_ref = entry["reference"] | {"sha256": "0" * 64}
    assert client.post(path, json=request | {"reference": bad_ref}, headers=owner).status_code == 409

    catalog = {"library_id": library_id, "limit": 1}
    pinned = {"library_id": library_id, **{k: entry["reference"][k] for k in ("design_id", "revision")}}
    script = model(
        tool_use("list_creative_elements", catalog, id_="catalog"),
        tool_use("get_creative_element", pinned, id_="pinned"),
        tool_use("estimate_creative_render", {"request": request}, id_="estimate"),
        text("Validated."),
    )
    conversation = _conversation(client, owner)
    assert _say(client, owner, conversation)["reply"] == "Validated."

    def result(index):
        [block] = _results(script.requests[index])
        assert not block["is_error"]
        assert "private-token" not in block["content"]
        return json.loads(block["content"])["untrusted_data"]

    [summary] = result(1)
    assert result(2) == summary and summary["reference"] == entry["reference"]
    assert result(3) == estimate.json()
    assert client.get("/v1/agent/costs", headers=owner).json()["provider"]["jobs"] == 0
    assert not dispatch


def test_creative_single_render_replays_do_not_claim_rest_or_reattribute_work(client, make_tenant, model, monkeypatch):  # noqa: F811
    from tests.test_creative_render_api import publish

    _, owner = make_tenant()
    dispatch = []
    monkeypatch.setattr("video_studio.worker.enqueue", dispatch.append)
    request = publish(client, owner) | {"format": "png"}
    rest = client.post("/v1/creative/renders", json=request, headers=owner | {"Idempotency-Key": "rest-original"})
    assert rest.status_code == 202
    assert list(map(str, dispatch)) == [rest.json()["id"]]
    conversation = _conversation(client, owner)

    for index, key in enumerate(("rest-original", "native-original", "native-original")):
        model(
            tool_use("submit_creative_render", {"request": request, "idempotency_key": key}, id_=f"one-{index}"), text()
        )
        _say(client, owner, conversation, "Render the saved design.")

    rest_id, agent_id = map(str, dispatch)
    actions = [_tool_events(run)[0] for run in reversed(_trace(client, owner, conversation))]
    assert [action["outcome"] for action in actions] == ["ok", "ok", "ok"]
    assert [action["job_id"] for action in actions] == [None, agent_id, None]
    assert [json.loads(action["result"])["untrusted_data"]["id"] for action in actions] == [rest_id, agent_id, agent_id]
    costs = client.get("/v1/agent/costs", headers=owner).json()["provider"]
    assert costs["agent_jobs"] == 1 and costs["jobs"] == 2
