"""The mounted model catalog and edit-job resolver use the native route and the real monthly budget ledger."""

from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from video_studio import descript_agent_models as models
from video_studio.config import Settings
from video_studio.db import AgentLedgerEntry, session_scope

PATH = "/v1/descript/agent/models"
EMPTY = {"availableModels": [], "aliases": []}
CANONICAL = "claude-haiku-5.5"


@pytest.fixture
def configured(monkeypatch):
    from video_studio.agent import runner

    def prohibit_client(*args, **kwargs):
        pytest.fail("Discovering or resolving a model attempted to build a provider client")

    monkeypatch.setattr(runner, "build_client", prohibit_client)

    def configure(**changes):
        values = {
            "agent_enabled": True,
            "anthropic_api_key": "test-provider",
            "openrouter_api_key": "test-provider",
            "agent_provider": "anthropic",
            "agent_monthly_budget_usd": 1000000,
        }
        settings = Settings(_env_file=None, **(values | changes))
        monkeypatch.setattr(models, "get_settings", lambda: settings)
        return settings

    return configure


def test_catalog_requires_auth_and_matches_published_schema(client):
    assert client.get(PATH).status_code == 401
    spec = client.get("/openapi.json").json()
    operation = spec["paths"][PATH]["get"]
    assert operation["operationId"] == "listAgentModels"
    assert set(operation["responses"]) == {"200", "401", "429"}
    schemas = spec["components"]["schemas"]
    assert set(schemas["AgentModelCatalog"]["required"]) == {"availableModels", "aliases"}
    assert set(schemas["AgentModel"]["required"]) == {"id", "cost"}
    assert set(schemas["AgentModelAlias"]["required"]) == {"id", "cost", "resolvesTo", "description"}
    assert set(schemas["AgentModel"]["properties"]["cost"]["enum"]) == {"low", "medium", "high"}


@pytest.mark.parametrize(
    ("provider", "raw"), [("anthropic", "claude-haiku-5-5"), ("openrouter", "anthropic/claude-haiku-5.5")]
)
def test_both_native_routes_and_every_advertised_request_resolve(client, make_tenant, configured, provider, raw):
    tenant, headers = make_tenant()
    settings = configured(agent_provider=provider)
    response = client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "availableModels": [{"id": "auto", "cost": "medium"}, {"id": CANONICAL, "cost": "low"}],
        "aliases": [
            {
                "id": "claude-haiku",
                "resolvesTo": CANONICAL,
                "description": "The configured Claude Haiku model.",
                "cost": "low",
            }
        ],
    }
    with session_scope() as db:
        for value, result in [(None, "auto"), ("auto", "auto"), (CANONICAL, CANONICAL), ("claude-haiku", CANONICAL)]:
            chosen = models.resolve_agent_model(settings, db, UUID(tenant), value)
            assert chosen == models.ResolvedAgentModel(provider, raw, result)
            assert settings.agent_model_id == settings.agent_priced_id == chosen.provider_model
        for unsupported in ("", "inherited", "claude-opus", "claude-opus-5.5", raw):
            with pytest.raises(HTTPException) as error:
                models.resolve_agent_model(settings, db, UUID(tenant), unsupported)
            assert error.value.status_code == 400
        assert (
            db.scalar(
                select(func.count()).select_from(AgentLedgerEntry).where(AgentLedgerEntry.tenant_id == UUID(tenant))
            )
            == 0
        )


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"agent_enabled": False}, 403),
        ({"anthropic_api_key": ""}, 403),
        ({"agent_model": "unpriced"}, 403),
        ({"agent_model": "", "agent_priced_model": ""}, 403),
        ({"agent_model": "auto", "agent_priced_model": "auto", "agent_model_cost_tier": "low"}, 403),
        ({"agent_model": "custom-id", "agent_priced_model": "custom-id"}, 403),
        ({"agent_input_usd_per_mtok": 5.0}, 403),
        ({"agent_max_tool_calls_per_run": 0}, 403),
        ({"agent_max_prompt_tokens": 1000}, 403),
        ({"agent_monthly_budget_usd": 0}, 402),
        ({"agent_tenant_monthly_budget_usd": 0}, 402),
        ({"agent_max_usd_per_run": 0.000001}, 402),
    ],
)
def test_unavailable_models_and_auto_stay_out_of_the_catalog(client, make_tenant, configured, changes, code):
    tenant, headers = make_tenant()
    settings = configured(**changes)
    assert client.get(PATH, headers=headers).json() == EMPTY
    with session_scope() as db, pytest.raises(HTTPException) as error:
        models.resolve_agent_model(settings, db, UUID(tenant), "auto")
    assert error.value.status_code == code


def test_custom_priced_model_requires_an_explicit_display_tier(client, make_tenant, configured):
    tenant, headers = make_tenant()
    raw = "example/configured-edit-model-v1"
    settings = configured(
        agent_provider="openrouter",
        agent_openrouter_model=raw,
        agent_openrouter_priced_model=raw,
        agent_model_cost_tier="high",
        agent_output_usd_per_mtok=8,
    )
    assert client.get(PATH, headers=headers).json() == {
        "availableModels": [{"id": "auto", "cost": "medium"}, {"id": raw, "cost": "high"}],
        "aliases": [],
    }
    with session_scope() as db:
        assert models.resolve_agent_model(settings, db, UUID(tenant), raw) == models.ResolvedAgentModel(
            "openrouter", raw, raw
        )


def test_workspace_budget_and_global_holds_control_availability_without_charging(client, make_tenant, configured):
    mine, headers = make_tenant()
    _, other_headers = make_tenant()
    settings = configured(agent_tenant_monthly_budget_usd=0.5)
    with session_scope() as db:
        entry = AgentLedgerEntry(
            tenant_id=UUID(mine),
            model=settings.agent_model_id,
            price_version="test",
            state="uncertain",
            reserved_micros=500000,
        )
        db.add(entry)
        db.flush()
        entry_id = entry.id
    assert client.get(PATH, headers=headers).json() == EMPTY
    assert client.get(PATH, headers=other_headers).json()["availableModels"]
    with session_scope() as db, pytest.raises(HTTPException) as error:
        models.resolve_agent_model(settings, db, UUID(mine))
    assert error.value.status_code == 402
    configured(agent_monthly_budget_usd=0.5)
    assert client.get(PATH, headers=other_headers).json() == EMPTY
    with session_scope() as db:
        row = db.get(AgentLedgerEntry, entry_id)
        assert (row.state, row.reserved_micros, row.actual_micros) == ("uncertain", 500000, None)
        row.state, row.actual_micros = "released", 0
    configured(agent_tenant_monthly_budget_usd=0.5)
    assert client.get(PATH, headers=headers).json()["availableModels"]
    with session_scope() as db:
        assert (
            db.scalar(
                select(func.count()).select_from(AgentLedgerEntry).where(AgentLedgerEntry.tenant_id == UUID(mine))
            )
            == 1
        )
