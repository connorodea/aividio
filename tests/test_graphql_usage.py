"""GraphQL usage slice: account limits and usage, agent costs, and agent memory notes."""

import pytest

from tests.test_agent import agent_on, model, text  # noqa: F401

pytestmark = pytest.mark.db

ACCOUNT = """{ account { tenantId name plan
  limits { monthlyRenderSeconds maxConcurrentJobs maxVideoSeconds maxUploadBytes maxUploadSeconds
           maxUploadStorageBytes maxExportResolution allowedExportResolutions }
  usage { periodStart periodEnd renderSecondsUsed jobsRunning } } }"""

EXPORT_CAPS = """{ exportCapabilities { plan maxExportResolution allowedResolutions allowedFps
  maxVideoSeconds maxUploadSeconds monthlyRenderSeconds presets } }"""

COSTS = """query($m: String) { agentCosts(month: $m) { month model priceVersion tenantCapUsd
  claude { reconciledUsd estimatedUsd chargedUsd modelCalls inputTokens outputTokens }
  provider { recordedUsd jobs jobsWithARecord agentRecordedUsd agentJobs notRecorded } } }"""

NOTE = "id text source runId createdAt"


def gql(client, headers, query, variables=None):
    return client.post("/v1/graphql", json={"query": query, "variables": variables or {}}, headers=headers)


def _data(r):
    body = r.json()
    assert r.status_code == 200 and "errors" not in body, r.text
    return body["data"]


def _add(client, h, text="Keep videos under 30 seconds"):
    q = f"mutation($t: String!) {{ addAgentNote(text: $t) {{ {NOTE} }} }}"
    return gql(client, h, q, {"t": text})


def test_account_matches_rest(client, make_tenant):
    tenant_id, h = make_tenant()
    got = _data(gql(client, h, ACCOUNT))["account"]
    rest = client.get("/v1/account", headers=h).json()
    assert got["tenantId"] == rest["tenant_id"] == tenant_id
    assert got["name"] == rest["name"] and got["plan"] == rest["plan"]
    assert got["limits"]["monthlyRenderSeconds"] == rest["limits"]["monthly_render_seconds"]
    assert got["limits"]["maxUploadStorageBytes"] == rest["limits"]["max_upload_storage_bytes"]
    assert got["limits"]["maxExportResolution"] == rest["limits"]["max_export_resolution"]
    assert got["limits"]["allowedExportResolutions"] == rest["limits"]["allowed_export_resolutions"]
    assert got["usage"]["periodStart"] == rest["usage"]["period_start"]

    caps_gql = _data(gql(client, h, EXPORT_CAPS))["exportCapabilities"]
    caps_rest = client.get("/v1/exports/capabilities", headers=h).json()
    assert caps_gql["plan"] == caps_rest["plan"]
    assert caps_gql["maxExportResolution"] == caps_rest["max_export_resolution"]
    assert caps_gql["allowedResolutions"] == caps_rest["allowed_resolutions"]
    assert caps_gql["allowedFps"] == caps_rest["allowed_fps"]
    assert caps_gql["maxVideoSeconds"] == caps_rest["max_video_seconds"]
    assert caps_gql["presets"] == caps_rest["presets"]
    assert got["usage"]["periodEnd"] == rest["usage"]["period_end"]
    assert got["usage"]["renderSecondsUsed"] == rest["usage"]["render_seconds_used"]
    assert got["usage"]["jobsRunning"] == rest["usage"]["jobs_running"]


def test_account_is_the_callers_own(client, make_tenant):
    a_id, ha = make_tenant("a")
    b_id, hb = make_tenant("b")
    assert _data(gql(client, ha, ACCOUNT))["account"]["tenantId"] == a_id
    assert _data(gql(client, hb, ACCOUNT))["account"]["tenantId"] == b_id


def test_agent_costs_match_rest(client, make_tenant):
    _, h = make_tenant()
    got = _data(gql(client, h, COSTS, {"m": "2026-10"}))["agentCosts"]
    rest = client.get("/v1/agent/costs", params={"month": "2026-10"}, headers=h).json()
    assert got["month"] == rest["month"] == "2026-10"
    assert got["model"] == rest["model"] and got["priceVersion"] == rest["price_version"]
    assert got["claude"]["chargedUsd"] == rest["claude"]["charged_usd"]
    assert got["claude"]["modelCalls"] == rest["claude"]["model_calls"]
    assert got["provider"]["jobs"] == rest["provider"]["jobs"]
    assert got["provider"]["notRecorded"] == rest["provider"]["not_recorded"]


def test_agent_costs_bad_month_is_invalid(client, make_tenant):
    _, h = make_tenant()
    err = gql(client, h, COSTS, {"m": "October"}).json()["errors"][0]
    assert err["extensions"]["code"] == "INVALID"
    assert "2026-10" in err["message"]


def test_add_and_list_notes(client, make_tenant):
    _, h = make_tenant()
    added = _data(_add(client, h))["addAgentNote"]
    assert added["text"] == "Keep videos under 30 seconds" and added["source"] == "user" and added["runId"] is None
    listed = _data(gql(client, h, f"{{ agentNotes {{ {NOTE} }} }}"))["agentNotes"]
    rest = client.get("/v1/agent/memory", headers=h).json()
    assert [n["id"] for n in listed] == [n["id"] for n in rest] == [added["id"]]
    assert listed[0]["text"] == rest[0]["text"]


def test_note_that_looks_like_a_key_is_invalid(client, make_tenant):
    _, h = make_tenant()
    err = _add(client, h, "my key is sk-abcdefghijklmnopqrstuvwxyz").json()["errors"][0]
    assert err["extensions"]["code"] == "INVALID"


def test_long_note_with_secret_is_invalid_and_never_echoed(client, make_tenant, caplog):
    _, h = make_tenant()
    long_secret = "vs_SecretHeadToken1234567890" + (" filler" * 50) + " vs_SecretTailToken0987654321"
    assert len(long_secret) > 300
    caplog.clear()
    r = _add(client, h, long_secret)
    assert r.status_code == 200, r.text
    err = r.json()["errors"][0]
    assert err.get("extensions") == {"code": "INVALID", "status": 422}
    assert "vs_SecretHeadToken" not in err["message"] and "vs_SecretTailToken" not in err["message"]
    assert "vs_SecretHeadToken" not in caplog.text and "vs_SecretTailToken" not in caplog.text


def test_agent_costs_are_isolated_between_tenants(client, make_tenant, model):  # noqa: F811
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    conv = _data(gql(client, ha, 'mutation { createAgentConversation(title: "c") { id } }'))["createAgentConversation"][
        "id"
    ]
    model(text("Billed to tenant A."))
    _data(
        gql(
            client,
            ha,
            'mutation($c: UUID!) { sendAgentMessage(conversationId: $c, text: "Hi") { reply } }',
            {"c": conv},
        )
    )
    costs_a = _data(gql(client, ha, COSTS))["agentCosts"]
    costs_b = _data(gql(client, hb, COSTS))["agentCosts"]
    assert costs_a["claude"]["modelCalls"] == 1 and costs_a["claude"]["chargedUsd"] > 0
    assert costs_b["claude"]["modelCalls"] == 0 and costs_b["claude"]["chargedUsd"] == 0


def test_delete_note(client, make_tenant):
    _, h = make_tenant()
    note = _data(_add(client, h))["addAgentNote"]
    q = "mutation($id: UUID!) { deleteAgentNote(id: $id) { id text } }"
    assert _data(gql(client, h, q, {"id": note["id"]}))["deleteAgentNote"]["id"] == note["id"]
    assert _data(gql(client, h, "{ agentNotes { id } }"))["agentNotes"] == []
    again = gql(client, h, q, {"id": note["id"]}).json()["errors"][0]
    assert again["extensions"]["code"] == "NOT_FOUND"


def test_other_tenant_cannot_read_or_delete_notes(client, make_tenant):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    note = _data(_add(client, ha))["addAgentNote"]
    assert _data(gql(client, hb, "{ agentNotes { id } }"))["agentNotes"] == []
    q = "mutation($id: UUID!) { deleteAgentNote(id: $id) { id } }"
    err = gql(client, hb, q, {"id": note["id"]}).json()["errors"][0]
    assert err["extensions"]["code"] == "NOT_FOUND"
    assert [n["id"] for n in client.get("/v1/agent/memory", headers=ha).json()] == [note["id"]]
