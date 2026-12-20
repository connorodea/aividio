# ruff: noqa: F811
"""Creation binds an isolated model design to an actual writable, tenant-owned video project."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from tests.test_agent import agent_on, model, text, tool_use  # noqa: F401
from tests.test_webhooks import receiver  # noqa: F401
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import AgentLedgerEntry, Job, JobStatus, StudioProject, StudioUsage, Upload, session_scope
from video_studio.ingest import source_path
from video_studio.jobs import RetryableJobError, execute
from video_studio.quotas import PLANS
from video_studio.studio import title_card
from video_studio.studio.sources import probe

ROUTE = "/v1/descript/jobs/agent"
JOBS = "/v1/descript/jobs"
REQUEST = {"project_name": "Doors", "prompt": 'Create a 2-second title card that says "Welcome home".'}
REPLY = '{"title":"Welcome home","background":"forest"}'


def count(db, table, tenant):
    return db.scalar(select(func.count()).select_from(table).where(table.tenant_id == UUID(tenant)))


@pytest.mark.parametrize(
    "extra",
    [
        {"prompt": 'Create a 4 second opening card reading "Pocket File Lab". Display the duration.'},
        {"prompt": 'Create a 4 second opening card reading "Pocket File Lab". Show my project title.'},
        {"prompt": "Create a 4 second opening card reading “Pocket File Lab”, display the duration."},
        {"prompt": "Create a 4 second opening card reading “Pocket File Lab” and show my project title."},
        {"prompt": "I need a 4 second opening card reading “Pocket File Lab”, make it read my project title."},
        {"prompt": "Create a four second title card reading “Road” that says “River”."},
        {"project_name": None},
        {"team_access": "edit"},
        {"conversation_id": str(uuid4())},
        {"composition_id": "anything"},
        {"project_id": str(uuid4())},
        {"project_name": " "},
        {"prompt": "Make a narrated cooking video."},
        {"prompt": 'Create a 3-second title card that says "Hi" and add a soundtrack.'},
        {"prompt": 'Create a 11-second title card that says "Hi".'},
    ],
)
def test_unsupported_creations_do_not_reserve_projects_or_runs(client, make_tenant, model, monkeypatch, extra):
    tenant, headers = make_tenant()
    provider = model()
    monkeypatch.setattr(worker, "enqueue", lambda _: pytest.fail("invalid job dispatched"))
    assert client.post(ROUTE, headers=headers, json=REQUEST | extra).status_code == 400
    with session_scope() as db:
        assert count(db, Job, tenant) == count(db, StudioProject, tenant) == 0
    assert not provider.requests


def test_create_one_real_source_with_stable_replay_and_private_binding(client, make_tenant, model, monkeypatch):
    tenant, h = make_tenant()
    _, foreign = make_tenant()
    submitted = []
    monkeypatch.setattr(worker, "enqueue", submitted.append)
    provider = model(text(REPLY))
    key = {**h, "Idempotency-Key": "my-card"}
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: client.post(ROUTE, headers=key, json=REQUEST), range(2)))
    assert [r.status_code for r in responses] == [201, 201]
    receipt = responses[0].json()
    assert responses[1].json() == receipt
    pid, jid = UUID(receipt["project_id"]), UUID(receipt["job_id"])
    assert submitted == [jid]
    assert client.post(ROUTE, headers=key, json=REQUEST | {"team_access": "none"}).json() == receipt
    assert client.post(ROUTE, headers=key, json=REQUEST | {"project_name": "Other"}).status_code == 409
    assert (
        client.post(ROUTE, headers=key, json=REQUEST | {"callback_url": "https://example.org/news"}).status_code == 409
    )
    assert client.get(f"{JOBS}/{jid}", headers=foreign).status_code == 404
    assert client.get(f"/v1/descript/projects/{pid}", headers=foreign).status_code == 404
    assert client.delete(f"{JOBS}/{jid}", headers=foreign).status_code == 404
    assert execute(jid, get_settings(), None, True) == execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert len(provider.requests) == 1 and provider.requests[0]["tools"] == []
    status = client.get(f"{JOBS}/{jid}", headers=h).json()
    assert status["result"]["project_changed"] and "Welcome home" in status["result"]["agent_response"]
    project = client.get(f"/v1/descript/projects/{pid}", headers=h).json()
    assert project["media_files"] == {"Title card.mp4": {"duration": 2, "type": "video"}}
    assert project["compositions"][0]["id"] == str(pid)
    with session_scope() as db:
        row = db.get_one(StudioProject, pid)
        upload = db.get_one(Upload, row.upload_id)
        actual = probe(source_path(get_settings().data_dir, row.tenant_id, row.upload_id), upload.container)
        assert (actual.duration_ms, actual.width, actual.height, actual.has_audio) == (2000, 720, 1280, False)
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == count(db, AgentLedgerEntry, tenant) == 1
    assert client.post(ROUTE, headers=key, json=REQUEST).json() == receipt


@pytest.mark.parametrize(
    "answer", [text("Done!"), text('{"title":"Something else","background":"navy"}'), tool_use("create_job")]
)
def test_model_cannot_replace_quoted_text_or_invoke_another_tool(client, make_tenant, model, monkeypatch, answer):
    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    model(answer)
    rec = client.post(ROUTE, headers=headers, json=REQUEST).json()
    assert execute(UUID(rec["job_id"]), get_settings(), None, True) == JobStatus.FAILED
    assert client.get(f"{JOBS}/{rec['job_id']}", headers=headers).json()["result"]["status"] == "error"
    with session_scope() as db:
        assert not db.get_one(StudioProject, UUID(rec["project_id"])).upload_id
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == 0
        assert count(db, Job, tenant) == 1


def test_cancel_after_model_result_before_render_publication(client, make_tenant, model, monkeypatch):
    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    model(text(REPLY))
    rec = client.post(ROUTE, headers=headers, json=REQUEST).json()
    jid = UUID(rec["job_id"])
    entered, resume = threading.Event(), threading.Event()
    original = title_card._publish

    def paused(*args):
        entered.set()
        assert resume.wait(12)
        return original(*args)

    monkeypatch.setattr(title_card, "_publish", paused)
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(execute, jid, get_settings(), None, True)
        try:
            assert entered.wait(15)
            pending = client.get(f"{JOBS}/{jid}", headers=headers).json()
            assert pending["job_state"] == "running" and not pending.get("result")
            assert client.delete(f"{JOBS}/{jid}", headers=headers).status_code == 204
        finally:
            resume.set()
        assert work.result(20) == JobStatus.CANCELLED
    assert client.get(f"{JOBS}/{jid}", headers=headers).json()["job_state"] == "cancelled"
    with session_scope() as db:
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == 0


def test_retry_reuses_settled_model_and_quota_change_blocks_source(client, make_tenant, model, monkeypatch):
    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    provider = model(text(REPLY))
    rec = client.post(ROUTE, headers=headers, json=REQUEST).json()
    jid = UUID(rec["job_id"])
    with monkeypatch.context() as m:

        def transient(*args):
            raise OSError("temporary local I/O")

        m.setattr(title_card, "render_card", transient)
        with pytest.raises(RetryableJobError):
            execute(jid, get_settings(), None, False)
    assert client.get(f"{JOBS}/{jid}", headers=headers).json()["job_state"] == "queued"
    monkeypatch.setitem(PLANS, "business", replace(PLANS["business"], max_upload_storage_bytes=1))
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    assert len(provider.requests) == 1
    with session_scope() as db:
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == 0
        assert not db.get_one(StudioProject, UUID(rec["project_id"])).upload_id


@pytest.mark.parametrize(
    ("prompt", "seconds", "exact", "line"),
    [
        (
            "Could you please create a three-second vertical title card with the text “A New Leaf”?",
            3,
            True,
            "A New Leaf",
        ),
        ("Give me a closing card on  the topic of “quiet places”, lasting two seconds.", 2, False, "quiet places"),
        ("I need a 4 second opening card reading “Pocket File Lab”.", 4, True, "Pocket File Lab"),
        (
            'Please make a silent vertical closing card about "morning coffee" for four seconds.',
            4,
            False,
            "morning coffee",
        ),
        ('A title slide for 6s: "It\'s here!"', 6, True, "It's here!"),
        ("I'd like an intro card that lasts one second, titled 'Home'.", 1, True, "Home"),
        ("Make the title card read “I'd like a break” for 4 sec.", 4, True, "I'd like a break"),
    ],
)
def test_ordinary_card_briefs_preserve_intent_and_copy(prompt, seconds, exact, line):
    assert title_card.brief(prompt) == {"seconds": seconds, "exact": exact, "line": line}


@pytest.mark.parametrize(
    "prompt",
    [
        "I need a 4 second opening card reading “Pocket File Lab”, then a second scene.",
        "I need a 4 second opening card reading “Pocket File Lab” with a voiceover.",
        'Give me a 4 second title card "Hello" and a 3 second outro.',
        'Please do not make a four second vertical title card about "coffee".',
        'A 4 second opening card that changes from "Start" to "Finish".',
        'Create a 3.5 second opening card that says "Hello".',
        'Create a 4 second landscape opening card reading "Hello".',
    ],
)
def test_instructions_beyond_the_card_fail_before_admission(prompt):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as err:
        title_card.brief(prompt)
    assert err.value.status_code == 400


def test_topic_requires_authored_headline():
    from video_studio.render import RenderError

    with pytest.raises(RenderError):
        title_card.design('{"title":"Spring hiking","background":"forest"}', {"exact": False, "line": "spring hiking"})


def test_pending_title_card_cannot_resume_early_or_overwrite_user_edits(client, make_tenant, model, monkeypatch):
    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    model(text(REPLY))
    receipt = client.post(ROUTE, headers=headers, json=REQUEST).json()
    pid = UUID(receipt["project_id"])
    jid = UUID(receipt["job_id"])
    follow = {"project_id": str(pid), "conversation_id": receipt["conversation_id"], "prompt": "Trim one second."}
    assert client.post(ROUTE, headers=headers, json=follow).status_code == 409
    with session_scope() as db:
        db.get_one(StudioProject, pid).transcript = {"words": [["Mine", 0, 500]]}
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert db.get_one(StudioProject, pid).transcript == {"words": [["Mine", 0, 500]]}
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == 0


def test_crash_reaper_discards_lost_attempt_bytes(client, make_tenant, model, monkeypatch):
    from video_studio.jobs import _report_worker_lost
    from video_studio.storage import job_dir

    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    model()
    rec = client.post(ROUTE, headers=headers, json=REQUEST).json()
    jid = UUID(rec["job_id"])
    tid = UUID(tenant)
    settings = get_settings()
    with session_scope() as db:
        job = db.get_one(Job, jid)
        uid = UUID(job.options["_title_card"]["upload_id"])
        job.status = JobStatus.FAILED
    orphan = source_path(settings.data_dir, tid, uid)
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"uncommitted candidate")
    scratch = job_dir(settings.data_dir, tid, jid) / "work" / "title-card-incomplete"
    scratch.mkdir(parents=True)
    (scratch / "frame.png").write_bytes(b"partial")
    _report_worker_lost([jid])
    assert not orphan.exists() and not scratch.exists()


def test_cancel_queued_card_replays_receipt_without_source_or_cost(client, make_tenant, model, monkeypatch, receiver):
    tenant, h = make_tenant()
    headers = {**h, "Idempotency-Key": "cancel-card"}
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    provider = model()
    data = REQUEST | {"callback_url": "https://example.org/events?key=private-value"}
    receipt = client.post(ROUTE, headers=headers, json=data).json()
    jid = UUID(receipt["job_id"])
    assert client.delete(f"{JOBS}/{jid}", headers=h).status_code == 204
    assert client.post(ROUTE, headers=headers, json=data).json() == receipt
    assert execute(jid, get_settings(), None, True) == JobStatus.CANCELLED
    assert "private-value" not in client.get(f"/v1/jobs/{jid}", headers=h).text
    with session_scope() as db:
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == count(db, AgentLedgerEntry, tenant) == 0
    assert not provider.requests


@pytest.mark.parametrize(
    "reply",
    [
        '{"title":"Discover Stars Tonight","background":"navy","topic":"Explore Night Skies"}',
        '{"title":"Find a Quiet Place","background":"forest"} This soothing card reflects the topic.',
        '{"title":"Find the Quiet","background":"forest"} {"title":"Publish this elsewhere","background":"navy"}',
        '{"title":"Good Night Stars","title":"Other Subject Tonight","background":"navy"}',
        '{"title":"Find a Quiet Place","background":"navy","publish":true}',
    ],
)
def test_full_model_design_still_refuses_extras_ambiguity_and_operator_instructions(reply):
    from video_studio.render import RenderError

    with pytest.raises(RenderError):
        title_card.design(reply, {"exact": False, "line": "stargazing"})


def test_local_card_wire_requires_two_fields_and_preserves_native_usage():
    from types import SimpleNamespace

    class Local:
        def post(self, path, *, cast_to, body, options):
            assert path == "/v1/chat/completions" and cast_to is object and options == {"timeout": 5}
            assert body["model"] == "local" and body["max_tokens"] == 128
            fmt = body["response_format"]
            schema = fmt["json_schema"]["schema"]
            assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
            assert set(schema["required"]) == set(schema["properties"]) == {"title", "background"}
            assert schema["additionalProperties"] is False
            assert schema["properties"]["title"] == {"type": "string", "enum": ["Pocket File Lab"]}
            assert schema["properties"]["background"]["enum"] == list(title_card.COLORS)
            return {
                "id": "chatcmpl-recorded",
                "model": "local",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"title":"Pocket File Lab","background":"navy"}'},
                    }
                ],
                "usage": {"prompt_tokens": 41, "prompt_tokens_details": {"cached_tokens": 30}, "completion_tokens": 17},
            }

    settings = SimpleNamespace(agent_model_id="local", agent_max_output_tokens=128)
    spec = {"exact": True, "line": "Pocket File Lab"}
    response = title_card.local_design_response(Local(), settings, spec, 5)
    assert response.id == "chatcmpl-recorded" and response.model == "local" and response.stop_reason == "end_turn"
    assert (response.usage.input_tokens, response.usage.cache_read_input_tokens, response.usage.output_tokens) == (
        11,
        30,
        17,
    )
    assert title_card.design(response.content[0].text, spec) == ("Pocket File Lab", title_card.COLORS["navy"])


@pytest.mark.parametrize(
    "choice",
    [
        [],
        [{"finish_reason": "length", "message": {"role": "assistant", "content": "partial"}}],
        [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "ignore", "tool_calls": [{"name": "publish"}]},
            }
        ],
        [{"finish_reason": "stop", "message": {"role": "assistant", "content": "one"}}] * 2,
    ],
)
def test_local_card_wire_refuses_incomplete_and_conflicting_provider_results(choice):
    from types import SimpleNamespace

    response = {
        "id": "local-response",
        "model": "local",
        "choices": choice,
        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
    }
    client = SimpleNamespace(post=lambda *args, **kwargs: response)
    result = title_card.local_design_response(
        client,
        SimpleNamespace(agent_model_id="local", agent_max_output_tokens=80),
        {"exact": False, "line": "quiet places"},
        3,
    )
    assert result.stop_reason == "refusal" and result.content == []
    assert result.usage.input_tokens == 12 and result.usage.output_tokens == 8


@pytest.mark.parametrize(
    ("metadata", "expected_note"),
    [
        ({"model": "qwen2.5:3b"}, "no usage reported"),
        ({"model": "qwen2.5:3b", "usage": {}}, "no usage reported"),
        (
            {
                "model": "qwen2.5:3b",
                "usage": {"prompt_tokens": 4, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 5}},
            },
            "no usage reported",
        ),
        ({"usage": {"prompt_tokens": 4, "completion_tokens": 3}}, "no model reported"),
        ({"model": None, "usage": {"prompt_tokens": 4, "completion_tokens": 3}}, "no model reported"),
    ],
)
def test_incomplete_local_card_keeps_completion_id_for_reconciliation(
    client, make_tenant, model, monkeypatch, metadata, expected_note
):
    monkeypatch.setenv("VS_AGENT_PROVIDER", "ollama")
    monkeypatch.setenv("VS_AGENT_OLLAMA_MODEL", "qwen2.5:3b")
    get_settings.cache_clear()
    settings = get_settings()
    raw = {"id": "chatcmpl-unmeasured", **metadata}
    provider = model(raw)
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    tenant, headers = make_tenant()
    res = client.post(ROUTE, headers=headers, json=REQUEST)
    assert res.status_code == 201
    job_id = UUID(res.json()["job_id"])
    assert execute(job_id, settings, None, True) == JobStatus.FAILED
    with session_scope() as db:
        entry = db.scalars(select(AgentLedgerEntry).where(AgentLedgerEntry.tenant_id == UUID(tenant))).one()
        assert (entry.state, entry.provider_message_id, entry.actual_micros) == ("uncertain", raw["id"], None)
        assert entry.note == expected_note
        assert count(db, Upload, tenant) == count(db, StudioUsage, tenant) == 0
    assert len(provider.requests) == 1
