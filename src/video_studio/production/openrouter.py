"""Checkpoint each OpenRouter request before sending it and each receipt before parsing creative output."""

import json
import math
import os
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

from video_studio.config import get_settings
from video_studio.director.llm import Director
from video_studio.research.llm import Usage

from .checkpoint import dump, now

URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "qwen/qwen3-30b-a3b-instruct-2507"


@dataclass
class GenerationUsage(Usage):
    generation_id: str | None


def report(calls, episode):
    settled = [row for row in calls if row["status"] == "metered"]
    known = sum((Decimal(str(row["usage"]["cost_usd"])) for row in settled), Decimal(0))
    complete = all(row["status"] in ("metered", "rejected") for row in calls)
    return {
        "episode": episode,
        "scope": "OpenRouter production planning agents",
        "currency": "USD",
        "calls": calls,
        "prompt_tokens_measured": sum(row["usage"]["prompt_tokens"] for row in settled),
        "completion_tokens_measured": sum(row["usage"]["completion_tokens"] for row in settled),
        "known_subtotal_usd": float(known),
        "openrouter_cost_usd": float(known) if complete else None,
        "accounting_complete": complete,
    }


class MeteredDirector(Director):
    """Admit each text call using the same episode receipts after a restart."""

    def can_afford(self, role=None):
        return self.chat.summary()["known_subtotal_usd"] < self.config.max_usd


class MeteredChat:
    url = URL

    def __init__(self, path: Path, episode: str):
        self.path = path
        self.episode = episode
        self.mark_dispatch = None

    def summary(self):
        if self.path.is_symlink():
            raise ValueError("Invalid cost report link")
        if not self.path.exists():
            return report([], self.episode)
        saved = json.loads(self.path.read_bytes())
        if saved["episode"] != self.episode:
            raise ValueError("The cost report belongs to a different episode")
        return report(saved["calls"], self.episode)

    def check_history(self, stages):
        """A missing receipt file must never turn a resumed episode into a zero-cost run."""
        bills = self.summary()["calls"]
        for stage, entry in stages.items():
            dispatches = {r.get("dispatch_id") for r in bills if r["stage"] == stage}
            if any(a.get("dispatch_id") and a["dispatch_id"] not in dispatches for a in entry["attempts"]):
                raise ValueError(f"The {stage} checkpoint and cost report disagree. Restore the episode receipts.")
            recorded = [u for a in entry["attempts"] for u in a.get("usage", [])]
            receipts = [r for r in bills if r["stage"] == stage and r["status"] == "metered"]
            for index, usage in enumerate(recorded):
                if generation_id := usage.get("generation_id"):
                    match = next((r for r in receipts if r.get("generation_id") == generation_id), None)
                else:
                    match = receipts[index] if index < len(receipts) else None
                if not match or any(
                    usage[k] != match["usage"][k] for k in ("prompt_tokens", "completion_tokens", "cost_usd")
                ):
                    raise ValueError(f"The {stage} checkpoint and cost report disagree. Restore the episode receipts.")
            if (
                entry["status"] == "running"
                and "dispatch_id" not in entry["attempts"][-1]
                and not any(r["stage"] == stage for r in bills)
            ):
                raise ValueError(f"Interrupted {stage} has no receipt. Check OpenRouter activity before retrying.")

    def structured(self, step, model, system, user, schema, budget, temperature=0.2, images=None):
        if images:
            raise ValueError("Production planning expects text")
        previous = self.summary()
        if not previous["accounting_complete"]:
            raise ValueError("Resolve the outstanding OpenRouter charge before sending another request")
        if budget.seconds_left() <= 0:
            raise ValueError("Episode planning time limit reached")
        if previous["known_subtotal_usd"] >= budget.max_usd:
            raise ValueError("Episode planning spend limit reached")
        key = get_settings().openrouter_api_key or os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise ValueError("Set VS_OPENROUTER_API_KEY or OPENROUTER_API_KEY for production agents")
        calls = previous["calls"]
        row = {"stage": step, "model_requested": model, "started_at": now(), "status": "unconfirmed"}
        calls.append(row)

        def save():
            dump(self.path, report(calls, self.episode))

        request = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": 1600,
            "provider": {"require_parameters": True},
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema.__name__, "strict": True, "schema": schema.model_json_schema()},
            },
        }
        row["dispatch_id"] = uuid4().hex
        if self.mark_dispatch:
            self.mark_dispatch(row["dispatch_id"])
        save()
        start = time.monotonic()
        try:
            with httpx.Client(follow_redirects=False) as client:
                response = client.post(
                    self.url,
                    headers={"Authorization": f"Bearer {key}", "X-Title": "Video Studio production"},
                    json=request,
                    timeout=min(120, budget.seconds_left()),
                )
        except httpx.RequestError as exc:
            raise ValueError("OpenRouter delivery is unconfirmed. Check the episode cost report.") from exc
        row.update(ended_at=now(), seconds=round(time.monotonic() - start, 3), http_status=response.status_code)
        if response.status_code in (400, 401, 402, 403, 404, 422, 429):
            row["status"] = "rejected"
        save()
        if not response.is_success:
            raise ValueError(f"OpenRouter returned HTTP {response.status_code} for {step}")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("OpenRouter returned an unreadable receipt")
        row.update(generation_id=body.get("id"), model=body.get("model"), provider=body.get("provider"))
        usage = body.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        choices = body.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        row["finish_reason"] = choice.get("finish_reason")
        save()
        cost, prompt, completion = (usage.get(k) for k in ("cost", "prompt_tokens", "completion_tokens"))
        if (
            type(cost) not in (float, int)
            or not math.isfinite(cost)
            or cost < 0
            or type(prompt) is not int
            or prompt < 0
            or type(completion) is not int
            or completion < 0
        ):
            raise ValueError("OpenRouter omitted valid usage or cost. Check the generation receipt.")
        row.update(status="metered", usage={"cost_usd": cost, "prompt_tokens": prompt, "completion_tokens": completion})
        for field in ("is_byok", "cost_details", "completion_tokens_details", "prompt_tokens_details"):
            if field in usage:
                row["usage"][field] = usage[field]
        save()
        budget.usage.append(
            GenerationUsage(step, row["model"] or model, prompt, completion, cost, row["seconds"], row["generation_id"])
        )
        if row["finish_reason"] != "stop":
            raise ValueError(f"Incomplete OpenRouter response for {step}")
        message = choice.get("message") or {}
        if not isinstance(message, dict) or message.get("tool_calls") or not isinstance(message.get("content"), str):
            raise ValueError(f"Expected a text response for {step}")
        return schema.model_validate_json(message["content"])
