"""Per-tool permission modes (docs/AGENT.md#permission-modes). The real SDK on a scripted transport; no network."""

import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select

from tests.test_agent import _conversation, _ledger, _results, agent_on, model, text, tool_use  # noqa: F401
from video_studio.agent import runner
from video_studio.config import get_settings
from video_studio.db import AgentAction, AgentConversation, AgentMessage, AgentRun, Job, JobStatus, session_scope


def _say(client, h, conversation, words="Hello"):
    return client.post(f"/v1/agent/conversations/{conversation}/messages", json={"text": words}, headers=h)


def _modes(client, h, conversation, **modes):
    res = client.put(f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": modes}, headers=h)
    assert res.status_code == 200, res.text
    return res.json()


def _answer(client, h, conversation, run, approve=True):
    return client.post(
        f"/v1/agent/conversations/{conversation}/runs/{run}/answer", json={"approve": approve}, headers=h
    )


def _jobs(tenant) -> int:
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == uuid.UUID(tenant)))


def _stored_tool_uses(conversation) -> int:
    with session_scope() as db:
        rows = db.scalars(select(AgentMessage.content).where(AgentMessage.conversation_id == uuid.UUID(conversation)))
        return sum(b.get("type") == "tool_use" for content in rows for b in content)


def _actions(conversation) -> list[tuple[str, str]]:
    with session_scope() as db:
        rows = db.execute(
            select(AgentAction.tool, AgentAction.outcome)
            .where(AgentAction.conversation_id == uuid.UUID(conversation))
            .order_by(AgentAction.created_at)
        ).all()
    return [tuple(r) for r in rows]


CREATE = {"topic": "How tides work"}


def test_ask_waits_then_yes_runs_exactly_what_was_shown(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    script = model(tool_use("create_job", CREATE), text("Started."))

    body = _say(client, h, conversation).json()
    run = body["run"]
    assert run["status"] == "waiting"
    assert run["asks"][0]["name"] == "create_job" and run["asks"][0]["input"] == CREATE
    # Nothing acted, history has no unanswered tool_use, and no money stays reserved while it waits.
    assert _jobs(tenant) == 0 and _stored_tool_uses(conversation) == 0
    assert [e.state for e in _ledger(uuid.UUID(run["id"]))] == ["settled"]
    assert run["claude_unsettled_usd"] == 0

    listed = client.get(f"/v1/agent/conversations/{conversation}/runs", headers=h).json()
    assert listed[0]["asks"][0]["id"] == run["asks"][0]["id"]

    res = _answer(client, h, conversation, run["id"])
    assert res.status_code == 200, res.text
    done = res.json()
    assert done["run"]["status"] == "succeeded" and done["run"]["asks"] is None and done["reply"] == "Started."
    assert _jobs(tenant) == 1
    assert _actions(conversation) == [("create_job", "ok")]
    # The model gets the tool_use and its result in order, on the same call count and tool count.
    sent = script.requests[-1]["messages"]
    assert sent[-2]["role"] == "assistant" and sent[-2]["content"][-1]["name"] == "create_job"
    assert _results(script.requests[-1])[0]["is_error"] is False
    assert done["run"]["model_calls"] == 2 and done["run"]["tool_calls"] == 1


def test_no_runs_nothing_and_tells_the_model(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    script = model(tool_use("create_job", CREATE), text("Understood."))
    run = _say(client, h, conversation).json()["run"]

    done = _answer(client, h, conversation, run["id"], approve=False).json()
    assert done["run"]["status"] == "succeeded" and done["reply"] == "Understood."
    assert _jobs(tenant) == 0
    assert _actions(conversation) == [("create_job", "declined")]
    result = _results(script.requests[-1])[0]
    assert result["is_error"] is True and "said no" in result["content"]


def test_a_waiting_run_blocks_new_messages_until_answered(client, make_tenant, model):  # noqa: F811
    _tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    script = model(tool_use("create_job", CREATE), text("No problem."), text("Hi."))
    run = _say(client, h, conversation).json()["run"]

    blocked = _say(client, h, conversation)
    assert blocked.status_code == 409 and "answer" in blocked.json()["detail"]
    assert len(script.requests) == 1

    assert _answer(client, h, conversation, run["id"], approve=False).status_code == 200
    assert _say(client, h, conversation).json()["reply"] == "Hi."


def test_one_answer_wins(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    model(tool_use("create_job", CREATE), text("Started."))
    run_id = _say(client, h, conversation).json()["run"]["id"]

    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(lambda _i: _answer(client, h, conversation, run_id).status_code, range(4)))
    assert codes == [200, 409, 409, 409]
    assert _jobs(tenant) == 1
    assert _answer(client, h, conversation, run_id).status_code == 409


def test_every_call_in_the_turn_waits_for_the_answer(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, cancel_job="ask")
    two = tool_use("list_jobs", {}, id_="toolu_a")
    two["content"].append(
        {"type": "tool_use", "id": "toolu_b", "name": "cancel_job", "input": {"job_id": str(uuid.uuid4())}}
    )
    script = model(two, text("Told you."))
    run = _say(client, h, conversation).json()["run"]
    assert [a["id"] for a in run["asks"]] == ["toolu_b"]
    assert _actions(conversation) == []

    _answer(client, h, conversation, run["id"], approve=False)
    assert _actions(conversation) == [("list_jobs", "ok"), ("cancel_job", "declined")]
    assert {r["tool_use_id"] for r in _results(script.requests[-1])} == {"toolu_a", "toolu_b"}


def test_yes_counts_as_the_grant_for_that_call_only(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant), topic="x", template="bold", status=JobStatus.QUEUED)
        db.add(job)
        db.flush()
        job_id = str(job.id)
    conversation = _conversation(client, h)
    _modes(client, h, conversation, cancel_job="ask")
    call = {"job_id": job_id}
    model(tool_use("cancel_job", call), text("Stopped."), tool_use("cancel_job", call, id_="toolu_2"), text("Asked."))
    run = _say(client, h, conversation).json()["run"]
    assert _answer(client, h, conversation, run["id"]).json()["run"]["status"] == "succeeded"
    assert _actions(conversation)[-1][1] != "denied"
    with session_scope() as db:
        assert db.get(Job, uuid.UUID(job_id)).status == JobStatus.CANCELLED
        assert db.get(AgentConversation, uuid.UUID(conversation)).granted_tools == []
    # ask: the next call asks again.
    assert _say(client, h, conversation).json()["run"]["status"] == "waiting"


def test_auto_leaves_the_grant_rule_alone(client, make_tenant, model):  # noqa: F811
    _tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, cancel_job="auto")
    model(tool_use("cancel_job", {"job_id": str(uuid.uuid4())}), text("I cannot."))
    assert _say(client, h, conversation).json()["run"]["status"] == "succeeded"
    assert _actions(conversation) == [("cancel_job", "denied")]


def test_check_first_asks_once_until_the_setting_changes(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="check_first")
    model(
        tool_use("create_job", {"topic": "One"}),
        text("One."),
        tool_use("create_job", {"topic": "Two"}, id_="toolu_2"),
        text("Two."),
        tool_use("create_job", {"topic": "Three"}, id_="toolu_3"),
    )
    run = _say(client, h, conversation).json()["run"]
    assert run["status"] == "waiting"
    assert _answer(client, h, conversation, run["id"]).json()["reply"] == "One."

    assert _say(client, h, conversation).json()["reply"] == "Two."
    assert _jobs(tenant) == 2

    saved = _modes(client, h, conversation, create_job="check_first")
    assert saved["approved_tools"] == []
    assert _say(client, h, conversation).json()["run"]["status"] == "waiting"


def test_editing_review_always_asks_for_the_exact_artifact(client, make_tenant, model, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, request_editing_review="check_first")
    project_id = str(uuid.uuid4())
    first = {"project_id": project_id, "stage": "look", "expected_revision": 3, "artifact_sha256": "a" * 64}
    second = {**first, "stage": "motion", "expected_revision": 5, "artifact_sha256": "b" * 64}
    calls = []

    def save_review(project, stage, body, tenant_id, db):
        calls.append((stage, body.artifact_sha256, tenant_id))
        return SimpleNamespace(
            id=uuid.uuid4(),
            project_id=project,
            brief="A brief",
            revision=body.expected_revision + 1,
            stages=[],
            next_action="motion",
        )

    monkeypatch.setattr("video_studio.studio_workflow_api.approve_stage", save_review)
    model(
        tool_use("request_editing_review", first),
        text("Reviewed."),
        tool_use("request_editing_review", second, id_="toolu_2"),
        text("Reviewed."),
    )
    run = _say(client, h, conversation).json()["run"]
    assert run["status"] == "waiting" and run["asks"][0]["input"] == first and not calls
    assert _answer(client, h, conversation, run["id"]).json()["run"]["status"] == "succeeded"
    assert calls == [("look", "a" * 64, uuid.UUID(tenant))]
    next_run = _say(client, h, conversation).json()["run"]
    assert next_run["status"] == "waiting" and next_run["asks"][0]["input"] == second
    assert len(calls) == 1


def test_check_first_no_is_not_remembered(client, make_tenant, model):  # noqa: F811
    _tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="check_first")
    model(tool_use("create_job", CREATE), text("Fine."), tool_use("create_job", CREATE, id_="toolu_2"))
    run = _say(client, h, conversation).json()["run"]
    _answer(client, h, conversation, run["id"], approve=False)
    assert _say(client, h, conversation).json()["run"]["status"] == "waiting"


def test_budget_gone_after_yes_still_stores_the_result(client, make_tenant, model, agent_on):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    script = model(tool_use("create_job", CREATE))
    run = _say(client, h, conversation).json()["run"]

    agent_on.setenv("VS_AGENT_MONTHLY_BUDGET_USD", "0.0000001")
    get_settings.cache_clear()
    done = _answer(client, h, conversation, run["id"]).json()
    assert done["run"]["status"] == "stopped" and done["run"]["stop_reason"] == "budget"
    assert _jobs(tenant) == 1 and len(script.requests) == 1
    assert _stored_tool_uses(conversation) == 1


def test_limits_carry_across_the_wait(client, make_tenant, model, agent_on):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    agent_on.setenv("VS_AGENT_MAX_CALLS_PER_RUN", "1")
    get_settings.cache_clear()
    script = model(tool_use("create_job", CREATE))
    run = _say(client, h, conversation).json()["run"]
    done = _answer(client, h, conversation, run["id"]).json()
    assert done["run"]["stop_reason"] == "call_limit" and len(script.requests) == 1
    assert _jobs(tenant) == 1


def test_nobody_to_ask_refuses_instead_of_waiting(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    script = model(tool_use("create_job", CREATE), text("I could not."))
    settings = get_settings()
    run_id = runner.start_run(settings, uuid.UUID(tenant), uuid.UUID(conversation), "go")
    turn = runner.run_turn(settings, uuid.UUID(tenant), uuid.UUID(conversation), run_id, can_ask=False)
    assert turn.reply == "I could not."
    assert _jobs(tenant) == 0 and _actions(conversation) == [("create_job", "denied")]
    assert "nobody" in _results(script.requests[-1])[0]["content"]
    with session_scope() as db:
        assert db.get(AgentRun, run_id).status == "succeeded"


def test_a_resumed_run_is_not_expired_by_its_old_start(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    model(tool_use("create_job", CREATE))
    run_id = uuid.UUID(_say(client, h, conversation).json()["run"]["id"])
    runner.claim_answer(uuid.UUID(tenant), uuid.UUID(conversation), run_id, True)
    with session_scope() as db:
        run = db.get(AgentRun, run_id)
        run.started_at = run.started_at.replace(year=2020)
    # Still running on its resume time, so a second message is refused rather than closing it.
    assert _say(client, h, conversation).status_code == 409


def test_other_tenant_cannot_answer_or_change_modes(client, make_tenant, model):  # noqa: F811
    tenant, h = make_tenant()
    _other, other_h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    model(tool_use("create_job", CREATE))
    run_id = _say(client, h, conversation).json()["run"]["id"]

    assert _answer(client, other_h, conversation, run_id).status_code == 404
    res = client.put(f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {}}, headers=other_h)
    assert res.status_code == 404
    other_conversation = _conversation(client, other_h)
    assert _answer(client, other_h, other_conversation, run_id).status_code == 404
    assert _jobs(tenant) == 0
    with session_scope() as db:
        assert db.get(AgentRun, uuid.UUID(run_id)).status == "waiting"


def test_settings_are_checked_and_the_model_has_no_route_to_them(client, make_tenant, model):  # noqa: F811
    _tenant, h = make_tenant()
    conversation = _conversation(client, h)
    bad = client.put(
        f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"no_such_tool": "ask"}}, headers=h
    )
    assert bad.status_code == 422
    bad = client.put(
        f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"create_job": "never"}}, headers=h
    )
    assert bad.status_code == 422
    saved = _modes(client, h, conversation, create_job="ask", list_jobs="auto")
    assert saved["tool_modes"] == {"create_job": "ask"}  # auto is the same as not listed
    script = model(text("Hello."))
    _say(client, h, conversation)
    names = {tool["name"] for tool in script.requests[0]["tools"]}
    assert not {n for n in names if "mode" in n or "grant" in n or "answer" in n or "approve" in n}


def test_answering_while_off_is_refused_and_modes_still_save(client, make_tenant, model, agent_on):  # noqa: F811
    _tenant, h = make_tenant()
    conversation = _conversation(client, h)
    _modes(client, h, conversation, create_job="ask")
    model(tool_use("create_job", CREATE))
    run_id = _say(client, h, conversation).json()["run"]["id"]
    agent_on.setenv("VS_AGENT_ENABLED", "false")
    get_settings.cache_clear()
    assert _answer(client, h, conversation, run_id).status_code == 503
    assert _modes(client, h, conversation)["tool_modes"] == {}
    with session_scope() as db:
        assert db.get(AgentRun, uuid.UUID(run_id)).status == "waiting"
