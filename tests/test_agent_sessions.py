"""Sessions: the event stream, wait=false, interrupt and steer (docs/AGENT.md#sessions). Real Postgres, the real SDK on
a scripted transport. A hook in the script does what a second person's request would do while the model is answering."""

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import anthropic
import httpx2 as httpx
import pytest
from sqlalchemy import func, select, update

from tests.test_agent import KEY, _conversation, _ledger, _message, agent_on, model, text, tool_use  # noqa: F401
from tests.test_agent_schedules import _create, _dispatch, _make_due, _occurrences, _schedule
from video_studio.agent import runner, schedules, tools
from video_studio.config import get_settings
from video_studio.db import AgentEvent, AgentMessage, AgentRun, Job, session_scope, utcnow

CREATE = {"topic": "How tides work"}


class During:
    """Answers each call from `script`, after running that call's hook, if it has one."""

    def __init__(self, *script, hooks=None):
        self.script, self.hooks, self.requests, self.calls = list(script), hooks or {}, [], 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        self.calls += 1
        hook = self.hooks.get(self.calls)
        if hook:
            hook()
        return httpx.Response(200, json=self.script.pop(0))


@pytest.fixture
def during(agent_on):  # noqa: F811
    def install(*script, hooks=None) -> During:
        state = During(*script, hooks=hooks)
        sdk = anthropic.Anthropic(
            api_key=KEY,
            base_url="https://api.anthropic.com",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(state)),
        )
        agent_on.setattr(runner, "build_client", lambda _settings: sdk)
        return state

    return install


def _say(client, h, conversation, words="Hello", **params):
    return client.post(
        f"/v1/agent/conversations/{conversation}/messages", params=params, json={"text": words}, headers=h
    )


def _events(client, h, conversation, after=0) -> list[dict]:
    response = client.get(f"/v1/agent/conversations/{conversation}/events", params={"after": after}, headers=h)
    assert response.status_code == 200, response.text
    return response.json()


def _kinds(client, h, conversation) -> list[str]:
    return [e["kind"] for e in _events(client, h, conversation)]


def _latest_run(conversation) -> uuid.UUID:
    with session_scope() as db:
        return db.scalar(
            select(AgentRun.id)
            .where(AgentRun.conversation_id == uuid.UUID(conversation))
            .order_by(AgentRun.started_at.desc())
            .limit(1)
        )


def _jobs(tenant) -> int:
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == uuid.UUID(tenant)))


def _user_texts(request: dict) -> list[str]:
    return [
        block["text"]
        for message in request["messages"]
        if message["role"] == "user"
        for block in message["content"]
        if block["type"] == "text"
    ]


def _follow(client, h, conversation, seconds=600) -> list[dict]:
    # create_job renders inline; poll below the 4/s read rate limit so long renders never 429.
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        events = _events(client, h, conversation)
        if events and events[-1]["kind"] in ("run_finished", "waiting"):
            return events
        time.sleep(0.3)
    raise AssertionError(f"the run did not end: {events}")


def _interrupt(tenant, conversation):
    return lambda: runner.request_interrupt(
        get_settings(), uuid.UUID(tenant), uuid.UUID(conversation), _latest_run(conversation)
    )


def _steer(tenant, conversation, words):
    return lambda: runner.add_steer(uuid.UUID(tenant), uuid.UUID(conversation), _latest_run(conversation), words)


# The event stream


def test_events_tell_the_run_in_order_and_hold_no_tool_input_or_result(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    during(tool_use("create_job", CREATE), text("Started."))

    assert _say(client, h, conversation, "Make a video").status_code == 200

    events = _events(client, h, conversation)
    assert [e["kind"] for e in events] == [
        "run_started",
        "model_call_started",
        "model_call_finished",
        "tool_started",
        "tool_finished",
        "model_call_started",
        "model_call_finished",
        "assistant_text",
        "run_finished",
    ]
    assert [e["seq"] for e in events] == list(range(1, 10))
    assert events[0]["data"]["text"] == "Make a video"
    assert events[-1]["data"] == {"status": "succeeded", "stop_reason": "end_turn", "reply": "Started."}
    assert "How tides work" not in json.dumps(events)
    # A cursor gives only what is new.
    assert [e["seq"] for e in _events(client, h, conversation, after=7)] == [8, 9]
    assert _events(client, h, conversation, after=9) == []


def test_events_belong_to_their_tenant_and_work_while_the_agent_is_off(client, make_tenant, during, agent_on):  # noqa: F811
    _, h = make_tenant()
    _, other = make_tenant()
    conversation = _conversation(client, h)
    during(text("Hi"))
    _say(client, h, conversation)
    url = f"/v1/agent/conversations/{conversation}/events"
    assert client.get(url, headers=other).status_code == 404
    agent_on.setenv("VS_AGENT_ENABLED", "false")
    get_settings.cache_clear()
    assert client.get(url, headers=h).status_code == 200


# wait=false


def test_wait_false_answers_at_once_and_the_run_finishes_behind_it(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    during(tool_use("create_job", CREATE), text("Started."))

    res = _say(client, h, conversation, "Make a video", wait="false")
    assert res.status_code == 202, res.text
    assert res.json()["run"]["id"] and res.json()["reply"] is None

    assert _follow(client, h, conversation)[-1]["data"]["reply"] == "Started."
    assert _jobs(tenant) == 1
    assert client.get(f"/v1/agent/conversations/{conversation}/runs", headers=h).json()[0]["status"] == "succeeded"


def test_wait_false_has_a_limit_and_every_refusal_gives_its_slot_back(client, make_tenant, during, agent_on):  # noqa: F811
    tenant, h = make_tenant()
    agent_on.setenv("VS_AGENT_MAX_BACKGROUND_RUNS", "1")
    get_settings.cache_clear()
    first, second = _conversation(client, h), _conversation(client, h)
    release = []

    def hold():
        while not release:
            time.sleep(0.01)

    during(text("One"), text("Two"), hooks={1: hold})
    assert _say(client, h, first, wait="false").status_code == 202
    busy = _say(client, h, second, wait="false")
    assert busy.status_code == 503 and busy.headers["retry-after"] == "60"
    # Refused before anything was stored, so the message can simply be sent again.
    with session_scope() as db:
        assert (
            db.scalar(
                select(func.count()).select_from(AgentMessage).where(AgentMessage.conversation_id == uuid.UUID(second))
            )
            == 0
        )
    release.append(True)
    _follow(client, h, first)
    # A 404 and a 409 must not use up the slot.
    assert _say(client, h, uuid.uuid4(), wait="false").status_code == 404
    assert _say(client, h, second, wait="false").status_code == 202
    _follow(client, h, second)


def test_answer_with_wait_false_goes_on_behind_the_response(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    res = client.put(
        f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"create_job": "ask"}}, headers=h
    )
    assert res.status_code == 200
    during(tool_use("create_job", CREATE), text("Started."))
    run = _say(client, h, conversation).json()["run"]
    assert run["status"] == "waiting"
    assert _kinds(client, h, conversation)[-1] == "waiting"

    res = client.post(
        f"/v1/agent/conversations/{conversation}/runs/{run['id']}/answer",
        params={"wait": "false"},
        json={"approve": True},
        headers=h,
    )
    assert res.status_code == 202, res.text
    assert _follow(client, h, conversation)[-1]["data"]["status"] == "succeeded"
    assert "answered" in _kinds(client, h, conversation)
    assert _jobs(tenant) == 1


# Interrupt


def test_interrupt_during_a_tool_stops_the_next_tool_and_keeps_history_valid(client, make_tenant, during, monkeypatch):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    two = _message(
        [
            {"type": "tool_use", "id": "toolu_1", "name": "create_job", "input": CREATE},
            {"type": "tool_use", "id": "toolu_2", "name": "create_job", "input": {"topic": "Second video"}},
        ],
        "tool_use",
    )
    state = during(two, text("Hello again"))
    real = tools.execute

    def execute_then_stop(*args, **kwargs):
        out = real(*args, **kwargs)
        _interrupt(tenant, conversation)()
        return out

    monkeypatch.setattr(tools, "execute", execute_then_stop)
    body = _say(client, h, conversation, "Make two").json()

    assert body["run"]["status"] == "stopped" and body["run"]["stop_reason"] == "interrupted"
    assert body["run"]["interrupted_at"]
    assert body["reply"] == runner.STOP_NOTES["interrupted"]
    assert _jobs(tenant) == 1 and state.calls == 1
    kinds = _kinds(client, h, conversation)
    assert kinds[-1] == "run_finished" and "interrupt_requested" in kinds
    # The conversation carries on, and the model is told what did not run.
    assert _say(client, h, conversation, "Thanks").json()["run"]["status"] == "succeeded"
    results = state.requests[-1]["messages"][-2]["content"]
    assert [r["tool_use_id"] for r in results] == ["toolu_1", "toolu_2"]
    assert "stopped this request" in results[1]["content"] and results[1]["is_error"] is True


def test_interrupt_during_a_model_call_charges_that_call_and_starts_nothing_more(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    state = during(tool_use("create_job", CREATE), hooks={1: lambda: _interrupt(tenant, conversation)()})
    body = _say(client, h, conversation, "Make a video").json()
    assert body["run"]["stop_reason"] == "interrupted"
    assert _jobs(tenant) == 0 and state.calls == 1
    assert [e.state for e in _ledger(uuid.UUID(body["run"]["id"]))] == ["settled"]
    assert body["run"]["claude_usd"] > 0


def test_interrupt_beats_a_question_the_model_was_about_to_ask(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    client.put(f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"create_job": "ask"}}, headers=h)
    during(tool_use("create_job", CREATE), hooks={1: lambda: _interrupt(tenant, conversation)()})
    body = _say(client, h, conversation, "Make a video").json()
    assert body["run"]["status"] == "stopped" and body["run"]["asks"] is None
    assert _jobs(tenant) == 0


def test_interrupt_ends_a_waiting_run_now_while_the_agent_is_off_and_only_for_its_owner(
    client,
    make_tenant,
    during,
    agent_on,  # noqa: F811
):
    tenant, h = make_tenant()
    _, other = make_tenant()
    conversation = _conversation(client, h)
    client.put(f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"create_job": "ask"}}, headers=h)
    during(tool_use("create_job", CREATE), text("Hi"))
    run = _say(client, h, conversation, "Make a video").json()["run"]
    url = f"/v1/agent/conversations/{conversation}/runs/{run['id']}/interrupt"

    assert client.post(url, headers=other).status_code == 404
    agent_on.setenv("VS_AGENT_ENABLED", "false")
    get_settings.cache_clear()
    res = client.post(url, headers=h)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "stopped" and res.json()["asks"] is None
    assert _jobs(tenant) == 0
    assert client.post(url, headers=h).status_code == 409
    agent_on.setenv("VS_AGENT_ENABLED", "true")
    get_settings.cache_clear()
    assert _say(client, h, conversation, "Hi").json()["run"]["status"] == "succeeded"


def test_interrupt_twice_on_a_running_run_is_one_request(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)

    def twice():
        _interrupt(tenant, conversation)()
        _interrupt(tenant, conversation)()

    during(text("Hi"), hooks={1: twice})
    _say(client, h, conversation)
    assert _kinds(client, h, conversation).count("interrupt_requested") == 1


@pytest.mark.usefixtures("only_own_schedules")
def test_a_person_stopping_a_schedule_run_does_not_count_as_a_failure(client, make_tenant, during):
    tenant, h = make_tenant()
    schedule = _create(client, h)
    _make_due(schedule["id"])
    [occurrence_id] = _dispatch(schedule["id"])

    def stop():
        with session_scope() as db:
            # Scoped to this tenant: the suite shares one database, so other tests can leave running rows.
            run = (
                db.execute(
                    select(AgentRun).where(AgentRun.tenant_id == uuid.UUID(tenant), AgentRun.status == "running")
                )
                .scalars()
                .one()
            )
            conversation, run_id = run.conversation_id, run.id
        runner.request_interrupt(get_settings(), uuid.UUID(tenant), conversation, run_id)

    during(text("Hi"), hooks={1: stop})
    assert schedules.run_occurrence(get_settings(), occurrence_id) == "stopped"
    assert _occurrences(schedule["id"])[0].detail == "interrupted"
    assert _schedule(schedule["id"]).consecutive_failures == 0


# Steer


def test_steer_reaches_the_next_model_call_after_the_tool_results(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    state = during(
        tool_use("list_jobs"), text("Fine, calm it is."), hooks={1: _steer(tenant, conversation, "Make it calm")}
    )
    body = _say(client, h, conversation, "Show my jobs").json()
    assert body["run"]["status"] == "succeeded" and body["run"]["steers_waiting"] == 0
    last = state.requests[-1]["messages"]
    assert last[-2]["content"][0]["type"] == "tool_result"
    assert last[-1] == {"role": "user", "content": [{"type": "text", "text": "Make it calm"}]}
    kinds = _kinds(client, h, conversation)
    assert kinds.index("steer_received") < kinds.index("steer_read")
    # It stays in the history for later calls.
    later = during(text("Yes"))
    _say(client, h, conversation, "More")
    assert _user_texts(later.requests[-1]) == ["Show my jobs", "Make it calm", "More"]


def test_steer_that_arrives_during_the_final_answer_is_still_read(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    state = during(text("All done."), text("Changed."), hooks={1: _steer(tenant, conversation, "Actually, shorter")})
    body = _say(client, h, conversation).json()
    assert state.calls == 2
    assert body["reply"] == "Changed." and body["run"]["status"] == "succeeded"
    second = state.requests[1]["messages"]
    assert second[-2]["content"][0]["text"] == "All done." and second[-1]["content"][0]["text"] == "Actually, shorter"


def test_steer_changes_no_limit_and_words_a_stopped_run_did_not_read_are_kept(client, make_tenant, during, agent_on):  # noqa: F811
    tenant, h = make_tenant()
    agent_on.setenv("VS_AGENT_MAX_CALLS_PER_RUN", "1")
    get_settings.cache_clear()
    conversation = _conversation(client, h)
    state = during(tool_use("list_jobs"), text("Hi"), hooks={1: _steer(tenant, conversation, "Keep this")})
    body = _say(client, h, conversation).json()
    assert body["run"]["stop_reason"] == "call_limit" and state.calls == 1
    _say(client, h, conversation, "Go on")
    assert _user_texts(state.requests[-1]) == ["Hello", "Keep this", "Go on"]


def test_steer_refusals(client, make_tenant, during, agent_on):  # noqa: F811
    tenant, h = make_tenant()
    _, other = make_tenant()
    conversation = _conversation(client, h)
    client.put(f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"create_job": "ask"}}, headers=h)
    during(tool_use("create_job", CREATE), text("Hi"))
    run = _say(client, h, conversation, "Make a video").json()["run"]
    url = f"/v1/agent/conversations/{conversation}/runs/{run['id']}"

    assert client.post(f"{url}/steer", json={"text": "x"}, headers=other).status_code == 404
    assert client.post(f"{url}/steer", json={"text": "x"}, headers=h).status_code == 409  # waiting
    assert client.post(f"{url}/steer", json={"text": ""}, headers=h).status_code == 422
    client.post(f"{url}/interrupt", headers=h)
    assert client.post(f"{url}/steer", json={"text": "x"}, headers=h).status_code == 409  # ended
    agent_on.setenv("VS_AGENT_ENABLED", "false")
    get_settings.cache_clear()
    assert client.post(f"{url}/steer", json={"text": "x"}, headers=h).status_code == 503


def test_steers_are_capped_and_racing_writers_keep_the_stream_in_order(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    accepted = []

    def flood():
        def one(i):
            try:
                runner.add_steer(uuid.UUID(tenant), uuid.UUID(conversation), _latest_run(conversation), f"word {i}")
                return True
            except runner.TooManySteers:
                return False

        with ThreadPoolExecutor(8) as pool:
            accepted.extend(pool.map(one, range(12)))

    state = during(text("One"), text("Two"), hooks={1: flood})
    _say(client, h, conversation)
    assert sum(accepted) == runner.MAX_WAITING_STEERS
    assert len([t for t in _user_texts(state.requests[-1]) if t.startswith("word")]) == runner.MAX_WAITING_STEERS
    seqs = [e["seq"] for e in _events(client, h, conversation)]
    assert seqs == list(range(1, len(seqs) + 1))


def test_the_model_cannot_reach_interrupt_or_steer():
    assert not {t.name for t in tools.TOOLS} & {"interrupt", "steer", "interrupt_run", "steer_run"}


# Resuming


def test_a_dead_run_closes_for_a_follower_and_the_conversation_resumes(client, make_tenant, during):
    tenant, h = make_tenant()
    conversation = _conversation(client, h)
    state = during(text("First answer."), text("Second answer."))
    _say(client, h, conversation, "First")
    run_id = runner.start_run(get_settings(), uuid.UUID(tenant), uuid.UUID(conversation), "Lost to a restart")
    assert _say(client, h, conversation, "Too soon").status_code == 409
    assert _events(client, h, conversation)[-1]["kind"] == "run_started"  # still within its time

    with session_scope() as db:
        db.execute(update(AgentRun).where(AgentRun.id == run_id).values(started_at=utcnow() - timedelta(hours=1)))
    last = _events(client, h, conversation)[-1]
    assert last["kind"] == "run_finished" and last["data"]["stop_reason"] == "abandoned"
    with session_scope() as db:
        assert db.get(AgentRun, run_id).status == "failed"
    assert _say(client, h, conversation, "Back again").json()["reply"] == "Second answer."
    assert _user_texts(state.requests[-1]) == ["First", "Lost to a restart", "Back again"]
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(AgentEvent).where(AgentEvent.run_id == run_id)) == 2
