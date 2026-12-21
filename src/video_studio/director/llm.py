"""Model routing, the per-job USD cap with graceful degrade, and record/replay of LLM calls.

Every LLM call in the director goes through `Director.ask`, which picks the stage's model, enforces the job cap,
and records per-stage tokens, cost and latency (the `Usage` rows of research.llm, shared with research).
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel

from video_studio.providers.base import ProviderError
from video_studio.providers.budget import BudgetCapExceeded
from video_studio.research.llm import Budget, Usage

log = logging.getLogger(__name__)
M = TypeVar("M", bound=BaseModel)

# Roles a stage can ask for. Settings map each to an OpenRouter model id. "orchestrator" is the one top-level
# coordinator (the brief); every other role is a worker on Haiku 5.5 (UPS-686).
ROLES = ("writer", "judge", "vision", "cheap", "verify", "orchestrator")
# Typical cost of one call per role (USD); the cap check starts from these. The text roles keep the 2026-10-25
# values, measured with Sonnet writer and judges, so the cap check stays conservative for Haiku 5.5. The orchestrator
# keeps the brief's old cheap-role value until its real cost is measured; the largest call seen raises it.
ROLE_COST = {
    "writer": 0.05,
    "judge": 0.03,
    "vision": 0.008,
    "cheap": 0.002,
    "verify": 0.02,
    "orchestrator": 0.002,
    "image": 0.04,
}


class Chat(Protocol):
    def structured(
        self,
        step: str,
        model: str,
        system: str,
        user: str,
        schema: type[M],
        budget: Budget,
        temperature: float = 0.2,
        images: list[bytes] | None = None,
        **kwargs,
    ) -> M: ...


@dataclass(frozen=True)
class DirectorConfig:
    models: dict[str, str]
    max_usd: float = 1.00
    # Above this share of the cap: one candidate per shot, no judge retries, final QA without the vision model.
    degrade_at: float = 0.7
    # Floor for the expected cost of one call (see Director.expected); the largest call seen per role raises it.
    reserve_usd: float = 0.01
    max_seconds: float = 1500
    candidates: int = 3
    max_retries: int = 2
    thresholds: dict[str, float] | None = None

    def threshold(self, stage: str, default: float) -> float:
        return (self.thresholds or {}).get(stage, default)


class CapReached(ProviderError):
    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class Director:
    """LLM access for the stages: model per role, cap checks, usage per stage."""

    def __init__(
        self,
        chat: Chat,
        config: DirectorConfig,
        budget: Budget | None = None,
        *,
        cost_high_water: dict[str, float] | None = None,
    ) -> None:
        self.chat, self.config = chat, config
        self.budget = budget or Budget(config.max_usd, config.max_seconds)
        self._largest: dict[str, float] = dict(cost_high_water or {})

    @property
    def cost_high_water(self) -> dict[str, float]:
        """Copy the observed per-role call-cost estimates for the next durable checkpoint."""
        return dict(self._largest)

    @property
    def spent(self) -> float:
        return self.budget.spent_usd

    @property
    def degraded(self) -> bool:
        return self.spent >= self.config.degrade_at * self.config.max_usd

    def expected(self, role: str | None) -> float:
        """What the next call for `role` will probably cost: the default for the role, or the most a call for it
        has cost in this job. A call starts only if this fits under the cap, so the cap holds unless one call costs
        more than any before it."""
        seen = self._largest.get(role or "", 0.0)
        return max(ROLE_COST.get(role or "", self.config.reserve_usd), seen, self.config.reserve_usd)

    def can_afford(self, role: str | None = None) -> bool:
        expected = self.expected(role)
        if self.budget.ledger is not None and self.budget.ledger.persistent:
            return self.budget.ledger.can_afford(expected)
        return self.spent + expected <= self.config.max_usd

    def ask(
        self,
        step: str,
        role: str,
        system: str,
        user: str,
        schema: type[M],
        temperature: float = 0.3,
        images: list[bytes] | None = None,
    ) -> M:
        ledger = self.budget.ledger
        persistent = ledger is not None and ledger.persistent
        # Persistent HTTP calls reserve atomically in OpenRouterChat, including corrective retries.
        # Do not pre-check here: a cached reply remains usable when the cap is fully spent.
        if not persistent and not self.can_afford(role):
            raise CapReached(
                f"the per-job cost cap (${self.config.max_usd:.2f}) was reached before {step} (${self.spent:.3f} spent)"
            )
        model = self.config.models[role]
        mark = len(self.budget.usage)
        kwargs = (
            {"reserve_usd": self.expected(role), "idempotency_key": ledger.make_key("director", step)}
            if persistent
            else {}
        )
        try:
            return self.chat.structured(
                step, model, system, user, schema, self.budget, temperature, images=images, **kwargs
            )
        except BudgetCapExceeded as exc:
            raise CapReached(str(exc)) from exc
        finally:
            cost = sum(u.cost_usd for u in self.budget.usage[mark:])
            self._largest[role] = max(self._largest.get(role, 0.0), cost)

    def charge(
        self,
        step: str,
        model: str,
        usd: float,
        seconds: float = 0.0,
        *,
        provider_request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        """Record non-LLM spend (AI images) against the same cap and persistent ledger."""
        self.budget.usage.append(
            Usage(step, model, 0, 0, round(usd, 6), round(seconds, 2), provider_request_id=provider_request_id)
        )
        ledger = self.budget.ledger
        if ledger is not None and ledger.persistent and usd > 0:
            key = idempotency_key or ledger.make_key("director-media", step, model)
            res = ledger.reserve(usd, f"director:{step}", idempotency_key=key, provider=model, model=model)
            if res.state != "settled":
                ledger.settle(res, usd, provider_request_id=provider_request_id)

    def usage_since(self, mark: int) -> list[Usage]:
        return self.budget.usage[mark:]


class RecordingChat:
    """Wraps a real chat and appends every validated reply to `path` (JSONL) for replay in tests."""

    def __init__(self, inner: Chat, path: Path) -> None:
        self.inner, self.path = inner, path
        path.parent.mkdir(parents=True, exist_ok=True)

    def structured(self, step, model, system, user, schema, budget, temperature=0.2, images=None, **kwargs):
        out = self.inner.structured(step, model, system, user, schema, budget, temperature, images=images, **kwargs)
        with self.path.open("a") as f:
            f.write(json.dumps({"step": step, "reply": out.model_dump(mode="json")}) + "\n")
        return out


class ReplayChat:
    """Answers each step with the next recorded reply for that step; records usage so cost logic still runs.

    A step with no reply left raises, so a test notices an unexpected extra call."""

    def __init__(self, replies: list[dict], cost_per_call: float = 0.001) -> None:
        self.queue: dict[str, list[dict]] = {}
        for r in replies:
            self.queue.setdefault(r["step"], []).append(r["reply"])
        self.calls: list[str] = []
        self.cost = cost_per_call
        self.last_user: dict[str, str] = {}
        self.images: dict[str, int] = {}

    @classmethod
    def from_file(cls, path: Path, **kw) -> "ReplayChat":
        return cls([json.loads(line) for line in path.read_text().splitlines() if line.strip()], **kw)

    def structured(self, step, model, system, user, schema, budget, temperature=0.2, images=None, **kwargs):
        budget.check(step)
        self.calls.append(step)
        self.last_user[step] = user
        self.images[step] = len(images or [])
        pending = self.queue.get(step) or []
        if not pending:
            raise AssertionError(f"no recorded reply left for step {step!r}")
        reply = pending.pop(0)
        budget.usage.append(Usage(step, model, 100, 50, self.cost, 0.01))
        return schema.model_validate(reply)
