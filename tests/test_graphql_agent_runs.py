"""GraphQL agent slice: conversations, runs, their actions, answers and schedules, through the REST handlers.
The real SDK runs on a scripted transport (tests/test_agent.py), so no test reaches the network or spends money."""

import pytest

from tests.test_agent import agent_on, model, text, tool_use  # noqa: F401

pytestmark = pytest.mark.db

RUN_FIELDS = (
    "id conversationId status stopReason model interruptedAt steersWaiting"
    " toolCalls modelCalls inputTokens outputTokens claudeUsd"
)
DAILY = {"name": "Daily", "prompt": "Make a video about tides", "cron": "0 9 * * *", "time_zone": "America/Denver"}


def gql(client, headers, query, variables=None):
    return client.post("/v1/graphql", json={"query": query, "variables": variables or {}}, headers=headers)


def _data(response, field):
    body = response.json()
    assert "errors" not in body, body
    return body["data"][field]


def _code(response):
    return response.json()["errors"][0]["extensions"]["code"]


def _start(client, h, title="graphql chat"):
    r = gql(client, h, "mutation($t: String) { createAgentConversation(title: $t) { id title } }", {"t": title})
    return _data(r, "createAgentConversation")


def _send(client, h, conversation, words="Hello"):
    q = (
        "mutation($c: UUID!, $w: String!) { sendAgentMessage(conversationId: $c, text: $w) "
        f"{{ reply run {{ {RUN_FIELDS} asks {{ id name input }} }} }} }}"
    )
    return gql(client, h, q, {"c": conversation, "w": words})


def test_status_and_tools(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    status = _data(gql(client, h, "{ agentStatus { available reason model tenantMonthUsd } }"), "agentStatus")
    assert status["available"] is True and status["tenantMonthUsd"] == 0
    tools = _data(gql(client, h, "{ agentTools { name description paid needsGrant } }"), "agentTools")
    assert "create_job" in {t["name"] for t in tools}


def test_create_list_and_get_conversation(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    made = _start(client, h)
    assert made["title"] == "graphql chat"
    listed = _data(gql(client, h, "{ agentConversations { id } }"), "agentConversations")
    assert [c["id"] for c in listed] == [made["id"]]
    got = _data(
        gql(
            client,
            h,
            "query($id: UUID!) { agentConversation(id: $id) { id grantedTools toolModes messages { seq role } } }",
            {"id": made["id"]},
        ),
        "agentConversation",
    )
    assert got["id"] == made["id"] and got["messages"] == []


def test_agent_off_is_a_clear_error(client, make_tenant):
    _, h = make_tenant()
    r = gql(client, h, "mutation { createAgentConversation { id } }")
    assert _code(r) == "SERVER_ERROR" and r.json()["errors"][0]["extensions"]["status"] == 503


def test_send_message_then_runs_and_actions(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _start(client, h)["id"]
    model(tool_use("list_jobs"), text("You have no videos."))
    turn = _data(_send(client, h, conversation), "sendAgentMessage")
    assert turn["reply"] == "You have no videos." and turn["run"]["status"] == "succeeded"

    runs = _data(
        gql(client, h, f"query($c: UUID!) {{ agentRuns(conversationId: $c) {{ {RUN_FIELDS} }} }}", {"c": conversation}),
        "agentRuns",
    )
    assert [r["id"] for r in runs] == [turn["run"]["id"]]
    actions = _data(
        gql(
            client,
            h,
            "query($c: UUID!, $r: UUID) { agentActions(conversationId: $c, runId: $r) { runId tool outcome } }",
            {"c": conversation, "r": turn["run"]["id"]},
        ),
        "agentActions",
    )
    assert actions == [{"runId": turn["run"]["id"], "tool": "list_jobs", "outcome": "ok"}]


def test_run_matches_rest(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _start(client, h)["id"]
    model(text("Hi."))
    _data(_send(client, h, conversation), "sendAgentMessage")
    q = (
        "query($c: UUID!) { agentRuns(conversationId: $c) "
        "{ id status model interruptedAt steersWaiting toolCalls modelCalls inputTokens claudeUsd startedAt } }"
    )
    got = _data(gql(client, h, q, {"c": conversation}), "agentRuns")[0]
    rest = client.get(f"/v1/agent/conversations/{conversation}/runs", headers=h).json()[0]
    assert got == {
        "id": rest["id"],
        "status": rest["status"],
        "model": rest["model"],
        "interruptedAt": rest["interrupted_at"],
        "steersWaiting": rest["steers_waiting"],
        "toolCalls": rest["tool_calls"],
        "modelCalls": rest["model_calls"],
        "inputTokens": rest["input_tokens"],
        "claudeUsd": rest["claude_usd"],
        "startedAt": got["startedAt"],
    }
    assert got["startedAt"][:19] == rest["started_at"][:19]


def test_answer_a_waiting_run(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    conversation = _start(client, h)["id"]
    modes = client.put(
        f"/v1/agent/conversations/{conversation}/tool-modes", json={"modes": {"list_jobs": "ask"}}, headers=h
    )
    assert modes.status_code == 200, modes.text
    model(tool_use("list_jobs"), text("None yet."))
    run = _data(_send(client, h, conversation), "sendAgentMessage")["run"]
    assert run["status"] == "waiting" and run["asks"][0]["name"] == "list_jobs" and run["asks"][0]["input"] == {}

    answer = (
        "mutation($c: UUID!, $r: UUID!, $a: Boolean!) { answerAgentRun(conversationId: $c, runId: $r, approve: $a) "
        "{ reply run { status asks { id } } } }"
    )
    done = _data(gql(client, h, answer, {"c": conversation, "r": run["id"], "a": True}), "answerAgentRun")
    assert done["reply"] == "None yet." and done["run"] == {"status": "succeeded", "asks": None}
    again = gql(client, h, answer, {"c": conversation, "r": run["id"], "a": True})
    assert _code(again) == "CONFLICT"


def test_other_tenant_cannot_read_or_drive_a_conversation(client, make_tenant, model):  # noqa: F811
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    conversation = _start(client, ha)["id"]
    assert _data(gql(client, hb, "{ agentConversations { id } }"), "agentConversations") == []
    v = {"c": conversation}
    for q in (
        "query($c: UUID!) { agentConversation(id: $c) { id } }",
        "query($c: UUID!) { agentRuns(conversationId: $c) { id } }",
        "query($c: UUID!) { agentActions(conversationId: $c) { id } }",
    ):
        assert _code(gql(client, hb, q, v)) == "NOT_FOUND", q
    model()  # no model call may happen for tenant B
    assert _code(_send(client, hb, conversation)) == "NOT_FOUND"
    answer = "mutation($c: UUID!, $r: UUID!) { answerAgentRun(conversationId: $c, runId: $r, approve: true) { reply } }"
    assert _code(gql(client, hb, answer, {"c": conversation, "r": conversation})) == "NOT_FOUND"


def test_schedules_list_get_and_isolation(client, make_tenant, agent_on):  # noqa: F811
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    created = client.post("/v1/agent/schedules", json=DAILY, headers=ha)
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    listed = _data(gql(client, ha, "{ agentSchedules { id name status cron timeZone } }"), "agentSchedules")
    assert listed == [
        {"id": sid, "name": "Daily", "status": "active", "cron": "0 9 * * *", "timeZone": "America/Denver"}
    ]
    one = "query($id: UUID!) { agentSchedule(id: $id) { id prompt mode runsDone } }"
    got = _data(gql(client, ha, one, {"id": sid}), "agentSchedule")
    assert got == {"id": sid, "prompt": DAILY["prompt"], "mode": "cron", "runsDone": 0}
    assert _data(gql(client, hb, "{ agentSchedules { id } }"), "agentSchedules") == []
    assert _code(gql(client, hb, one, {"id": sid})) == "NOT_FOUND"


def test_bad_limit_is_a_clear_error(client, make_tenant):
    _, h = make_tenant()
    err = gql(client, h, "{ agentConversations(limit: 1000) { id } }").json()["errors"][0]
    assert "between 1 and 100" in err["message"]


def test_invalid_conversation_and_message_bodies_return_invalid_code(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    too_long = "vs_SecretTitleToken123456789 " * 10
    bad_conv = gql(
        client, h, "mutation($t: String) { createAgentConversation(title: $t) { id } }", {"t": too_long}
    ).json()["errors"][0]
    assert bad_conv.get("extensions") == {"code": "INVALID", "status": 422}
    assert "vs_SecretTitleToken" not in bad_conv["message"]

    conv = _start(client, h)["id"]
    bad_msg = gql(
        client, h, 'mutation($c: UUID!) { sendAgentMessage(conversationId: $c, text: "") { reply } }', {"c": conv}
    ).json()["errors"][0]
    assert bad_msg.get("extensions") == {"code": "INVALID", "status": 422}


def test_tenant_month_usd_is_isolated_between_tenants(client, make_tenant, model):  # noqa: F811
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    conv = _start(client, ha)["id"]
    model(text("Counted for tenant A only."))
    _data(_send(client, ha, conv), "sendAgentMessage")

    status_a = _data(gql(client, ha, "{ agentStatus { tenantMonthUsd } }"), "agentStatus")
    status_b = _data(gql(client, hb, "{ agentStatus { tenantMonthUsd } }"), "agentStatus")
    assert status_a["tenantMonthUsd"] > 0
    assert status_b["tenantMonthUsd"] == 0
