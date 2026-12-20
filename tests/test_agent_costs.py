"""The cost view, the per-conversation trace and reconciliation: real Postgres, the real SDK on a scripted transport."""

import json
import subprocess
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from tests.test_agent import _conversation, _error, _ledger, _say, text, tool_use
from tests.test_agent import agent_on as agent_on  # noqa: F401
from tests.test_agent import model as model  # noqa: F401
from video_studio import cli, pipeline
from video_studio.agent import budget, costs
from video_studio.config import get_settings
from video_studio.db import AgentAction, AgentLedgerEntry, Job, session_scope
from video_studio.metadata import write_bundle
from video_studio.providers.budget import CostBudget
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider


@pytest.fixture(autouse=True)
def _jobs_stay_queued(monkeypatch):
    """These tests are about the records of a job, so no video is made for each one."""
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


# One scripted call: 1000 input and 100 output tokens at the default prices.
CALL_USD = (1000 * 0.10 + 100 * 0.50) / 1_000_000


def _make_a_job(client, h, model):
    model(tool_use("create_job", {"topic": "How tides work"}), text("Started."))
    conversation = _conversation(client, h)
    turn = _say(client, h, conversation, "Make a video")
    return conversation, turn["run"]["id"]


def _costs(client, h, **params):
    response = client.get("/v1/agent/costs", params=params, headers=h)
    assert response.status_code == 200, response.text
    return response.json()


# Costs


def test_costs_work_while_the_agent_is_off(client, make_tenant):
    _, h = make_tenant()
    body = _costs(client, h)
    assert body["claude"]["charged_usd"] == 0 and body["claude"]["model_calls"] == 0
    assert body["provider"]["recorded_usd"] == 0 and body["provider"]["not_recorded"]
    assert body["month"] == datetime.now(UTC).strftime("%Y-%m")


@pytest.mark.parametrize("month", ["2026-13", "2026-1", "nonsense", "2026-00", "9999-12", "2026-1x"])
def test_bad_month_is_refused(client, make_tenant, month):
    _, h = make_tenant()
    response = client.get("/v1/agent/costs", params={"month": month}, headers=h)
    assert response.status_code == 422 and "2026-10" in response.json()["detail"]


def test_december_rolls_into_the_next_year():
    start, end = costs.month_range("2026-12", datetime.now(UTC))
    assert (start.year, start.month, end.year, end.month) == (2026, 12, 2027, 1)


def test_reconciled_money_estimates_and_providers_are_kept_apart(client, make_tenant, model):
    tenant, h = make_tenant()
    _make_a_job(client, h, model)
    with session_scope() as db:
        action = db.execute(
            select(AgentAction).where(AgentAction.tool == "create_job", AgentAction.tenant_id == uuid.UUID(str(tenant)))
        ).scalar_one()
        db.get(Job, action.job_id).result = {"research": {"cost_usd": 0.02}, "media_cost_usd": 0.1}
        db.add(
            Job(tenant_id=uuid.UUID(str(tenant)), topic="by hand", result={"metadata": {"title": "x", "cost_usd": 0.5}})
        )
        db.add(Job(tenant_id=uuid.UUID(str(tenant)), topic="no record", result={"sha256": "x"}))
    body = _costs(client, h)
    claude, provider = body["claude"], body["provider"]
    assert claude["reconciled_usd"] == pytest.approx(2 * CALL_USD) and claude["estimated_usd"] == 0
    assert claude["model_calls"] == claude["reconciled_calls"] == 2
    assert claude["input_tokens"] == 2000 and claude["output_tokens"] == 200
    assert claude["reserved_for_reconciled_usd"] > claude["reconciled_usd"]
    assert provider["recorded_usd"] == pytest.approx(0.62) and provider["agent_recorded_usd"] == pytest.approx(0.12)
    assert (provider["jobs"], provider["jobs_with_a_record"], provider["agent_jobs"]) == (3, 2, 1)
    assert body["model"] == "claude-haiku-5-5" and body["price_version"]


def test_another_tenants_money_is_not_shown(client, make_tenant, model):
    _, h = make_tenant()
    _, other = make_tenant()
    _make_a_job(client, h, model)
    body = _costs(client, other)
    assert body["claude"]["model_calls"] == 0 and body["provider"]["jobs"] == 0


def test_a_month_shows_only_its_own_entries(client, make_tenant, model):
    _, h = make_tenant()
    _, run_id = _make_a_job(client, h, model)
    with session_scope() as db:
        for entry in db.execute(select(AgentLedgerEntry).where(AgentLedgerEntry.run_id == run_id)).scalars():
            entry.created_at = datetime(2026, 1, 15, tzinfo=UTC)
    assert _costs(client, h)["claude"]["model_calls"] == 0
    assert _costs(client, h, month="2026-01")["claude"]["model_calls"] == 2


def test_the_model_can_read_costs_and_no_other_tenants(client, make_tenant, model):
    _, h = make_tenant()
    _make_a_job(client, h, model)
    _, other = make_tenant()
    script = model(tool_use("get_costs"), text("Nothing yet."))
    _say(client, other, _conversation(client, other), "What did I spend?")
    result = json.loads(script.requests[1]["messages"][-1]["content"][0]["content"])["untrusted_data"]
    # Only this run's own first call: the other tenant's two calls and its job are not here.
    assert result["claude"]["model_calls"] == 1 and result["provider"]["jobs"] == 0


def test_job_provider_usd_does_not_count_research_twice_on_a_director_job():
    value = costs.job_provider_usd
    assert value({"director": {"cost_usd": 0.5}, "research": {"cost_usd": 0.1}}) == 0.5
    assert value({"research": {"cost_usd": 0.1}, "media_cost_usd": 0.2, "metadata": {"cost_usd": 0.01}}) == 0.31
    assert value({"media_cost_usd": 0}) == 0
    for nothing in (
        None,
        "text",
        [],
        {},
        {"sha256": "x"},
        {"research": {"claims": 1}},
        {"director": {"cost_usd": "1"}},
    ):
        assert value(nothing) is None


# Trace


def test_trace_shows_each_call_result_and_cost_in_order(client, make_tenant, model):
    _, h = make_tenant()
    conversation, run_id = _make_a_job(client, h, model)
    with session_scope() as db:
        job_id = db.execute(select(AgentAction).where(AgentAction.run_id == run_id)).scalar_one().job_id
        db.get(Job, job_id).result = {"media_cost_usd": 0.25}
    response = client.get(f"/v1/agent/conversations/{conversation}/trace", headers=h)
    assert response.status_code == 200
    [run] = response.json()
    assert run["run"]["id"] == run_id
    assert [e["kind"] for e in run["events"]] == ["model_call", "tool_call", "model_call"]
    first, tool, _second = run["events"]
    assert first["state"] == "settled" and first["estimated"] is False
    assert first["charged_usd"] == pytest.approx(CALL_USD) and first["reserved_usd"] > first["charged_usd"]
    assert first["input_tokens"] == 1000 and first["provider_message_id"].startswith("msg_")
    assert tool["tool"] == "create_job" and tool["outcome"] == "ok"
    assert tool["job_id"] == str(job_id) and tool["job_status"] == "queued" and tool["provider_usd"] == 0.25
    assert str(job_id) in tool["result"] and tool["arguments"] == {"topic": "<text, 14 characters>"}


def test_reading_a_job_does_not_claim_it_for_the_agent(client, make_tenant, model):
    _, h = make_tenant()
    conversation, run_id = _make_a_job(client, h, model)
    with session_scope() as db:
        job_id = str(db.execute(select(AgentAction).where(AgentAction.run_id == run_id)).scalar_one().job_id)
    model(tool_use("get_job", {"job_id": job_id}), text("Queued."))
    _say(client, h, conversation, "How is it going?")
    [newest, _older] = client.get(f"/v1/agent/conversations/{conversation}/trace", headers=h).json()
    tool = next(e for e in newest["events"] if e["kind"] == "tool_call")
    assert tool["tool"] == "get_job" and tool["job_id"] is None and job_id in tool["result"]


def test_trace_of_another_tenants_conversation_is_404(client, make_tenant, model):
    _, h = make_tenant()
    _, other = make_tenant()
    conversation, _ = _make_a_job(client, h, model)
    assert client.get(f"/v1/agent/conversations/{conversation}/trace", headers=other).status_code == 404


def test_a_failed_call_shows_as_an_estimate(client, make_tenant, model):
    _, h = make_tenant()
    model(_error(500))
    conversation = _conversation(client, h)
    _say(client, h, conversation)
    [run] = client.get(f"/v1/agent/conversations/{conversation}/trace", headers=h).json()
    [event] = run["events"]
    assert event["state"] == "uncertain" and event["estimated"] is True
    assert event["charged_usd"] == event["reserved_usd"] > 0 and event["note"] == "status 500"


# Reconciling


def test_uncertain_charge_counts_until_an_operator_reconciles_it(client, make_tenant, model, capsys):
    _, h = make_tenant()
    model(_error(500))
    turn = _say(client, h, _conversation(client, h))
    [entry] = _ledger(turn["run"]["id"])
    body = _costs(client, h)["claude"]
    assert body["uncertain_calls"] == 1 and body["reconciled_usd"] == 0
    assert body["estimated_usd"] == body["charged_usd"] == entry.reserved_micros / budget.MICROS

    capsys.readouterr()
    assert cli.main(["agent-costs"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in report["to_reconcile"]] == [str(entry.id)]
    assert report["budget_usd"] == 50 and report["remaining_usd"] == pytest.approx(50 - body["charged_usd"])

    assert cli.main(["agent-reconcile", str(entry.id), "--usd", "0.0012", "--note", "console 2026-11-01"]) == 0
    capsys.readouterr()
    body = _costs(client, h)["claude"]
    assert (
        body["uncertain_calls"] == 0 and body["estimated_usd"] == 0 and body["reconciled_usd"] == pytest.approx(0.0012)
    )
    [entry] = _ledger(turn["run"]["id"])
    assert entry.state == "settled" and entry.note == "reconciled: console 2026-11-01"
    assert entry.actual_micros == 1200

    # It is settled now, so a second figure cannot replace the first.
    assert cli.main(["agent-reconcile", str(entry.id), "--usd", "0", "--note", "again"]) == 1
    assert "already settled" in capsys.readouterr().err
    assert _ledger(turn["run"]["id"])[0].actual_micros == 1200
    assert cli.main(["agent-costs"]) == 0
    assert json.loads(capsys.readouterr().out)["to_reconcile"] == []


@pytest.mark.parametrize(
    ("entry_id", "usd", "code"),
    [("not-a-uuid", "1", 2), (str(uuid.uuid4()), "nan", 2), (str(uuid.uuid4()), "abc", 2), (str(uuid.uuid4()), "1", 1)],
)
def test_reconcile_refuses_bad_input(agent_on, entry_id, usd, code):
    assert cli.main(["agent-reconcile", entry_id, "--usd", usd, "--note", "x"]) == code


def test_a_call_that_may_still_be_running_cannot_be_reconciled(client, make_tenant, model):
    tenant, h = make_tenant()
    model(text())
    turn = _say(client, h, _conversation(client, h))
    settings = get_settings()
    entry_id = budget.reserve(settings, uuid.UUID(str(tenant)), uuid.UUID(turn["run"]["id"]), 500)
    with pytest.raises(budget.ReconcileRefused, match="still be running"):
        budget.reconcile(settings, entry_id, 100, "too early")
    with pytest.raises(budget.ReconcileRefused, match="negative"):
        budget.reconcile(settings, entry_id, -1, "x")
    with session_scope() as db:
        assert [e.id for e in budget.unresolved(settings, db, datetime.now(UTC))] == []
        db.get(AgentLedgerEntry, entry_id).created_at = datetime.now(UTC) - timedelta(hours=1)
    with session_scope() as db:
        assert [e.id for e in budget.unresolved(settings, db, datetime.now(UTC))] == [entry_id]
    budget.reconcile(settings, entry_id, 100, "dead worker")
    with session_scope() as db:
        assert db.get(AgentLedgerEntry, entry_id).state == "settled"


def test_agent_costs_refuses_a_bad_month(database, capsys):
    assert cli.main(["agent-costs", "--month", "soon"]) == 2
    assert "2026-10" in capsys.readouterr().err


# What jobs record


def test_ai_media_exposes_each_tiers_budget(monkeypatch):
    monkeypatch.setenv("VS_FAL_API_KEY", "x")
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "y")
    get_settings.cache_clear()
    budgets: list = []
    try:
        pipeline._ai_media(get_settings(), budgets)
    finally:
        get_settings.cache_clear()
    assert len(budgets) == 2 and all(isinstance(b, CostBudget) for b in budgets)


def test_a_finished_video_records_its_media_spend(tmp_path):
    spent = CostBudget(1.0)
    spent.charge(0.03, "image")
    providers = pipeline.Providers(
        DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS(), media_budgets=(spent, CostBudget(1.0))
    )
    summary = pipeline.run_pipeline("How tides work", tmp_path, providers, get_settings())
    assert summary["media_cost_usd"] == 0.03
    assert json.loads((tmp_path / "verify.json").read_text())["media_cost_usd"] == 0.03
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0",
         str(tmp_path / "output.mp4")],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "h264,1080,1920" in probe and "aac" in probe

    # A free video records nothing rather than a zero that reads as measured.
    free = tmp_path / "free"
    free.mkdir()
    plain = pipeline.Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())
    assert "media_cost_usd" not in pipeline.run_pipeline("How tides work", free, plain, get_settings())
    bundle = write_bundle(tmp_path, get_settings())
    assert "cost_usd" not in bundle  # the fallback title made no model call
