"""The editing models available through Studio's configured, priced agent route.

The compatibility result reports "auto" for automatic selection. Explicit model and family selections report
the catalog's canonical ID. Keep provider_model separately when pinning the actual SDK route for a queued job.
Catalog reads never reserve funds. The native runner reserves the full prompt and output before each model call.
"""

import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from video_studio.agent import budget
from video_studio.config import Settings, get_settings
from video_studio.db import utcnow
from video_studio.descript_http import DescriptRoute, error_responses

Cost = Literal["low", "medium", "high"]
_HAIKU = {"anthropic": "claude-haiku-5-5", "openrouter": "anthropic/claude-haiku-5.5"}


class AgentModel(BaseModel):
    id: str
    cost: Cost


class AgentModelAlias(AgentModel):
    resolvesTo: str
    description: str


class AgentModelCatalog(BaseModel):
    availableModels: list[AgentModel]
    aliases: list[AgentModelAlias]


@dataclass(frozen=True)
class ResolvedAgentModel:
    provider: str
    provider_model: str
    resolved_model: str


def _catalog(
    settings: Settings, db: Session, tenant_id: UUID, *, prompt: str | None = None, title_card: dict | None = None
) -> AgentModelCatalog:
    from video_studio.agent import runner, tools

    model = settings.agent_model_id
    if runner.unavailable_reason(settings) or settings.agent_max_tool_calls_per_run == 0:
        if settings.agent_enabled and settings.agent_monthly_budget_usd == 0:
            raise HTTPException(402, "The editing budget cannot cover a model call.")
        raise HTTPException(403, "The editing agent is unavailable.")
    # Native runs and ledger entries store the model in a 100-character column. Reserved response markers are
    # never an explicit provider model. OpenRouter's dynamic route cannot pin a priced model for the native runner.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}", model) or model in {
        "auto",
        "inherited",
        "openrouter/auto",
    }:
        raise HTTPException(403, "The editing model is unavailable.")
    haiku = model == _HAIKU.get(settings.agent_provider)
    cost = "low" if settings.agent_provider == "ollama" else settings.agent_model_cost_tier
    if cost is None:
        default_prices = all(
            getattr(settings, name) == field.default
            for name, field in Settings.model_fields.items()
            if name.startswith("agent_") and name.endswith("_usd_per_mtok")
        )
        if not haiku or not default_prices:
            raise HTTPException(403, "The editing model has no configured cost tier.")
        cost = "low"

    # A clean conversation, one character, and no saved notes are a lower bound. The actual prompt, tools,
    # usage and concurrent reservations can still change what the runner admits after this read.
    messages = [{"role": "user", "content": [{"type": "text", "text": prompt or "x"}]}]
    # Project UUIDs have fixed wire length; the zero UUID measures the scoped SDK request without loading a project.
    reference = UUID(int=0)
    if title_card:
        from video_studio.studio.title_card import SYSTEM, model_input

        system, definitions, messages = SYSTEM, [], model_input(title_card)
    else:
        system, definitions = runner.project_system(reference), tools.definitions(reference)
    tokens = budget.estimate_prompt_tokens([system, "", definitions, messages])
    if tokens > settings.agent_max_prompt_tokens:
        if prompt is not None:
            raise HTTPException(400, "The prompt exceeds the editing model limit.")
        raise HTTPException(403, "The editing model cannot fit its tools in the configured prompt limit.")
    minimum = budget.reservation_micros(settings, tokens)
    now = utcnow()
    tenant_cap = settings.agent_tenant_monthly_budget_usd
    if minimum and (
        minimum > budget.to_micros(settings.agent_max_usd_per_run)
        or budget.spent_micros(db, now) + minimum > budget.to_micros(settings.agent_monthly_budget_usd)
        or tenant_cap is not None
        and budget.spent_micros(db, now, tenant_id) + minimum > budget.to_micros(tenant_cap)
    ):
        raise HTTPException(402, "The editing budget cannot cover a model call.")
    canonical = "claude-haiku-5.5" if haiku else model
    aliases = (
        [
            AgentModelAlias(
                id="claude-haiku", resolvesTo=canonical, description="The configured Claude Haiku model.", cost=cost
            )
        ]
        if haiku
        else []
    )
    return AgentModelCatalog(
        availableModels=[
            AgentModel(id="auto", cost="low" if settings.agent_provider == "ollama" else "medium"),
            AgentModel(id=canonical, cost=cost),
        ],
        aliases=aliases,
    )


def resolve_agent_model(
    settings: Settings,
    db: Session,
    tenant_id: UUID,
    requested: str | None = None,
    *,
    prompt: str | None = None,
    title_card: dict | None = None,
) -> ResolvedAgentModel:
    """Resolve a new job's choice; HTTP 400 rejects unknown IDs, 402 insufficient funds and 403 unavailable routes."""
    catalog = _catalog(settings, db, tenant_id, prompt=prompt, title_card=title_card)
    selected = "auto" if requested is None else requested
    ids = {model.id: model.id for model in catalog.availableModels}
    ids.update({alias.id: alias.resolvesTo for alias in catalog.aliases})
    if selected not in ids:
        raise HTTPException(400, "Choose an available editing model.")
    return ResolvedAgentModel(settings.agent_provider, settings.agent_model_id, ids[selected])


def agent_models_router() -> APIRouter:
    from video_studio.api import DbSession, TenantId

    router = APIRouter(route_class=DescriptRoute)

    @router.get("/agent/models", operation_id="listAgentModels", responses=error_responses())
    def list_agent_models(tenant_id: TenantId, db: DbSession) -> AgentModelCatalog:
        """List the editing models this workspace can request from the configured Studio agent."""
        try:
            return _catalog(get_settings(), db, tenant_id)
        except HTTPException as exc:
            if exc.status_code not in (402, 403):
                raise
            return AgentModelCatalog(availableModels=[], aliases=[])

    return router
