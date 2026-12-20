"""Per-plan monthly budget for paid LLM calls made by POST /v1/scripts and POST /v1/research (UPS-694)."""

from datetime import UTC, datetime
from unittest import mock

import pytest

from video_studio import ratelimit
from video_studio.config import get_settings
from video_studio.providers.base import ProviderError, Script
from video_studio.quotas import check_llm_calls

SCRIPT = "[ocean at dusk] The moon pulls on the ocean. <break 1s> As Earth turns, coasts pass through the bulge."


@pytest.fixture
def budget(monkeypatch):
    """Set the per-plan monthly LLM call budgets through config, then reload settings."""

    def _set(free: int | None = None, pro: int | None = None, business: int | None = None) -> None:
        for name, value in (
            ("VS_LLM_CALLS_FREE_MONTHLY", free),
            ("VS_LLM_CALLS_PRO_MONTHLY", pro),
            ("VS_LLM_CALLS_BUSINESS_MONTHLY", business),
        ):
            if value is not None:
                monkeypatch.setenv(name, str(value))
        get_settings.cache_clear()

    yield _set
    get_settings.cache_clear()


@pytest.fixture
def writer():
    """A script writer that counts how often the paid provider is called."""
    fake = mock.Mock(name="writer")
    fake.name = "openrouter"
    fake.generate.return_value = Script(title="Tides", sentences=["The moon pulls on the ocean."])
    with mock.patch("video_studio.pipeline.build_script_provider", return_value=fake) as build:
        yield build, fake


@pytest.fixture
def research():
    with mock.patch(
        "video_studio.fish_agent_api.run_voice_research",
        return_value={
            "topic": "Tides",
            "mode_used": "general",
            "medical": False,
            "title": "Tides",
            "summary": "s",
            "key_points": [],
            "suggested_angles": ["a", "b", "c"],
            "script_preview": "p",
            "sources": [],
        },
    ) as run:
        yield run


# ---------- pure admission ----------


def test_check_llm_calls_allows_under_the_limit_and_denies_at_it():
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    period = datetime(2026, 11, 1, tzinfo=UTC).date()
    assert check_llm_calls(3, 2, period, now, anchor_day=1).allowed
    denied = check_llm_calls(3, 3, period, now, anchor_day=1)
    assert not denied.allowed
    assert "monthly" in denied.reason
    # The next period starts 1 Dec 00:00 UTC: 20 days, 12 hours after 10 Nov 12:00.
    assert denied.retry_after_s == 20 * 86400 + 12 * 3600


def test_check_llm_calls_with_a_zero_budget_is_always_denied():
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    period = datetime(2026, 11, 1, tzinfo=UTC).date()
    assert not check_llm_calls(0, 0, period, now, anchor_day=1).allowed


# ---------- config and tier ----------


def test_each_plan_budget_comes_from_config(budget, monkeypatch):
    from video_studio.llm_budget import monthly_llm_calls

    budget(free=7, pro=70, business=700)
    settings = get_settings()
    assert monthly_llm_calls(settings, "free") == 7
    assert monthly_llm_calls(settings, "pro") == 70
    assert monthly_llm_calls(settings, "business") == 700
    assert monthly_llm_calls(settings, "unknown-plan") == 7  # unknown plans fall back to free, as plan_for does


def test_script_and_research_routes_use_a_stricter_rate_tier():
    assert ratelimit.tier_for("POST", "/v1/scripts") == "llm"
    assert ratelimit.tier_for("POST", "/v1/research") == "llm"
    write, llm = ratelimit.LIMITS["write"], ratelimit.LIMITS["llm"]
    assert llm.capacity < write.capacity
    assert llm.refill_per_s < write.refill_per_s


# ---------- /v1/scripts ----------


def test_free_tenant_at_the_cap_gets_429_and_the_provider_is_not_called(client, make_tenant, budget, writer):
    build, fake = writer
    budget(free=2)
    _, h = make_tenant("free", plan="free")
    codes = [client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h).status_code for _ in range(2)]
    assert codes == [200, 200]
    r = client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h)
    assert r.status_code == 429, r.text
    assert "monthly" in r.json()["detail"]
    assert int(r.headers["Retry-After"]) >= 1
    assert build.call_count == 2
    assert fake.generate.call_count == 2


def test_budget_is_counted_per_tenant(client, make_tenant, budget, writer):
    budget(free=1)
    _, a = make_tenant("a", plan="free")
    _, b = make_tenant("b", plan="free")
    assert client.post("/v1/scripts", json={"topic": "How tides work"}, headers=a).status_code == 200
    assert client.post("/v1/scripts", json={"topic": "How tides work"}, headers=a).status_code == 429
    assert client.post("/v1/scripts", json={"topic": "How tides work"}, headers=b).status_code == 200


def test_failed_provider_calls_still_count(client, make_tenant, budget):
    budget(free=2)
    _, h = make_tenant("flaky", plan="free")
    fake = mock.Mock(name="writer")
    fake.name = "openrouter"
    fake.generate.side_effect = ProviderError("upstream timeout", retryable=True)
    with mock.patch("video_studio.pipeline.build_script_provider", return_value=fake) as build:
        codes = [client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h).status_code for _ in range(2)]
        assert codes == [503, 503]
        r = client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h)
    assert r.status_code == 429
    assert build.call_count == 2 and fake.generate.call_count == 2


def test_own_script_makes_no_llm_call_and_is_not_counted(client, make_tenant, budget, writer):
    build, _ = writer
    budget(free=1)
    _, h = make_tenant("own", plan="free")
    for _ in range(3):
        r = client.post("/v1/scripts", json={"topic": "Tides", "script": SCRIPT}, headers=h)
        assert r.status_code == 200, r.text
    assert build.call_count == 0


def test_refused_medical_topic_is_not_counted(client, make_tenant, budget, writer, monkeypatch):
    build, _ = writer
    budget(free=1)
    monkeypatch.setenv("VS_RESEARCH", "auto")
    get_settings.cache_clear()
    _, h = make_tenant("med", plan="free")
    r = client.post("/v1/scripts", json={"topic": "BPC-157 for tendon healing"}, headers=h)
    assert r.status_code == 422
    assert build.call_count == 0
    assert client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h).status_code == 200


# ---------- /v1/research ----------


def test_research_at_the_cap_is_429_and_research_is_not_run(client, make_tenant, budget, research):
    budget(free=1)
    _, h = make_tenant("r-free", plan="free")
    assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=h).status_code == 200
    r = client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=h)
    assert r.status_code == 429, r.text
    assert "monthly" in r.json()["detail"]
    assert int(r.headers["Retry-After"]) >= 1
    assert research.call_count == 1


def test_research_failures_count(client, make_tenant, budget):
    from video_studio.fish_agent import FishAgentError

    budget(free=1)
    _, h = make_tenant("r-fail", plan="free")
    with mock.patch(
        "video_studio.fish_agent_api.run_voice_research", side_effect=FishAgentError("no sources", status_code=503)
    ) as run:
        assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=h).status_code == 503
        assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=h).status_code == 429
    assert run.call_count == 1


def test_research_budget_is_per_tenant_and_separate_per_plan(client, make_tenant, budget, research):
    budget(free=1, pro=2)
    _, free = make_tenant("free", plan="free")
    _, pro = make_tenant("pro", plan="pro")
    assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=free).status_code == 200
    assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=free).status_code == 429
    assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=pro).status_code == 200
    assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=pro).status_code == 200
    assert client.post("/v1/research", json={"topic": "Octopus hearts"}, headers=pro).status_code == 429


# ---------- the other paths to the same paid calls ----------


def test_studio_research_action_counts_against_the_budget(client, make_tenant, budget, research):
    budget(free=1)
    _, h = make_tenant("action-free", plan="free")
    body = {"action": "research_topic", "arguments": {"topic": "Octopus hearts", "mode": "general"}}
    assert client.post("/v1/fish-agent/action", json=body, headers=h).status_code == 200
    r = client.post("/v1/fish-agent/action", json=body, headers=h)
    assert r.status_code == 429, r.text
    assert research.call_count == 1


def test_agent_write_script_counts_against_the_budget(make_tenant, budget, writer):
    import uuid

    from fastapi import HTTPException

    from video_studio.agent import tools
    from video_studio.db import session_scope

    build, _ = writer
    budget(free=1)
    tenant_id, _ = make_tenant("agent-free", plan="free")
    with session_scope() as db:
        ctx = tools.Context(tenant_id=uuid.UUID(tenant_id), run_id=uuid.uuid4(), tool_use_id="t1", db=db)
        assert tools._write_script(ctx, tools.WriteScript(topic="How tides work")).sentences
        with pytest.raises(HTTPException) as refused:
            tools._write_script(ctx, tools.WriteScript(topic="How tides work"))
    assert refused.value.status_code == 429
    assert build.call_count == 1
