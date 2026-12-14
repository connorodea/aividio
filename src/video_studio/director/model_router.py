"""Multi-model section router and batch cost estimator (G68).

Routes each script section to an ordered preference list of commercial video/image models
by content category, supports legacy Aividio model aliases, estimates per-section and batch
cost before spending, and falls back gracefully down the preference list to local generation.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_studio.config import Settings, get_settings
from video_studio.path_guard import PathGuardError, require_regular_file
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import BudgetCapExceeded, CostBudget, estimate_model_cost

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelExecutionReceipt:
    """Receipt returned by an executor with actual settled cost and optional provider request id."""

    path: Path
    actual_usd: float | None = None
    provider_request_id: str | None = None


@dataclass(frozen=True)
class ModelAliasSpec:
    alias: str
    provider: str  # "replicate" | "fal" | "openai" | "local"
    model_id: str
    license: str
    commercial_use: bool = True
    supports_i2v: bool = False
    unit_price_usd: float = 0.0
    unit: str = "second"  # "second" | "clip" | "image" | "run"

    def estimate_cost(self, duration_s: float) -> float:
        if self.provider == "local":
            return 0.0
        qty = max(1.0, float(duration_s)) if self.unit == "second" else 1.0
        canonical = estimate_model_cost(
            self.provider,
            self.model_id,
            quantity=qty,
            expected_unit=self.unit,
        )
        if canonical.estimated_usd is not None:
            return round(float(canonical.estimated_usd), 4)
        if self.unit_price_usd <= 0.0:
            return 0.0
        return round(qty * self.unit_price_usd, 4)


# Unified alias registry preserving legacy Aividio aliases + Studio native models.
MODEL_REGISTRY: dict[str, ModelAliasSpec] = {
    # Replicate video / image models
    "minimax-video-01": ModelAliasSpec(
        alias="minimax-video-01",
        provider="replicate",
        model_id="minimax/video-01-live",
        license="Commercial API (MiniMax via Replicate)",
        supports_i2v=True,
        unit_price_usd=0.06,
        unit="second",
    ),
    "luma-ray": ModelAliasSpec(
        alias="luma-ray",
        provider="replicate",
        model_id="luma/ray",
        license="Commercial API (Luma via Replicate)",
        supports_i2v=True,
        unit_price_usd=0.07,
        unit="second",
    ),
    "hunyuan-video": ModelAliasSpec(
        alias="hunyuan-video",
        provider="replicate",
        model_id="tencent/hunyuan-video",
        license="Tencent Hunyuan Community License",
        supports_i2v=False,
        unit_price_usd=0.04,
        unit="second",
    ),
    "wan2.1": ModelAliasSpec(
        alias="wan2.1",
        provider="replicate",
        model_id="wan-ai/wan2.1-t2v-14b",
        license="Apache-2.0 (Alibaba Wan 2.1)",
        supports_i2v=False,
        unit_price_usd=0.04,
        unit="second",
    ),
    "wan-2.2": ModelAliasSpec(
        alias="wan-2.2",
        provider="replicate",
        model_id="wan-video/wan-2.2-i2v-fast",
        license="Apache-2.0 (Alibaba Wan 2.2)",
        supports_i2v=True,
        unit_price_usd=0.05,
        unit="clip",
    ),
    "flux-schnell": ModelAliasSpec(
        alias="flux-schnell",
        provider="replicate",
        model_id="black-forest-labs/flux-schnell",
        license="Apache-2.0 (FLUX.1 [schnell])",
        supports_i2v=False,
        unit_price_usd=0.003,
        unit="image",
    ),
    # fal.ai video models
    "kling-2.1": ModelAliasSpec(
        alias="kling-2.1",
        provider="fal",
        model_id="fal-ai/kling-video/v2.1/master",
        license="Commercial API (Kling via fal.ai)",
        supports_i2v=True,
        unit_price_usd=0.09,
        unit="second",
    ),
    "minimax-fal": ModelAliasSpec(
        alias="minimax-fal",
        provider="fal",
        model_id="fal-ai/minimax/video-01-live",
        license="Commercial API (MiniMax via fal.ai)",
        supports_i2v=True,
        unit_price_usd=0.06,
        unit="second",
    ),
    "hunyuan-fal": ModelAliasSpec(
        alias="hunyuan-fal",
        provider="fal",
        model_id="fal-ai/hunyuan-video",
        license="Tencent Hunyuan Community License",
        supports_i2v=False,
        unit_price_usd=0.04,
        unit="second",
    ),
    "runway-gen3": ModelAliasSpec(
        alias="runway-gen3",
        provider="fal",
        model_id="fal-ai/runway-gen3/turbo",
        license="Commercial API (Runway via fal.ai)",
        supports_i2v=True,
        unit_price_usd=0.08,
        unit="second",
    ),
    "ltx-video": ModelAliasSpec(
        alias="ltx-video",
        provider="fal",
        model_id="fal-ai/ltx-video",
        license="OpenRAIL-M (LTX-Video via fal.ai)",
        supports_i2v=False,
        unit_price_usd=0.02,
        unit="clip",
    ),
    # OpenAI direct image (approved replacement gpt-image-1; legacy alias preserved)
    "dalle-3": ModelAliasSpec(
        alias="dalle-3",
        provider="openai",
        model_id="gpt-image-1",
        license="Commercial API (OpenAI gpt-image-1)",
        supports_i2v=False,
        unit_price_usd=0.063,
        unit="image",
    ),
    # Local (free)
    "local": ModelAliasSpec(alias="local", provider="local", model_id="local", license="Apache-2.0"),
    "ken_burns": ModelAliasSpec(
        alias="ken_burns", provider="local", model_id="ken_burns", license="Apache-2.0", supports_i2v=True
    ),
    "text_card": ModelAliasSpec(alias="text_card", provider="local", model_id="text_card", license="Apache-2.0"),
    "gradient": ModelAliasSpec(alias="gradient", provider="local", model_id="gradient", license="Apache-2.0"),
    "particles": ModelAliasSpec(alias="particles", provider="local", model_id="particles", license="Apache-2.0"),
}

# Content category -> ordered preference list of model aliases (always ending with local fallback).
ROUTING_RULES: dict[str, tuple[str, ...]] = {
    "cinematic": ("kling-2.1", "runway-gen3", "luma-ray", "minimax-video-01", "local"),
    "product": ("minimax-video-01", "minimax-fal", "kling-2.1", "local"),
    "nature": ("hunyuan-video", "luma-ray", "hunyuan-fal", "wan2.1", "local"),
    "abstract": ("wan2.1", "hunyuan-video", "local"),
    "text_card": ("text_card", "local"),
    "title_card": ("text_card", "local"),
    "stat_card": ("text_card", "local"),
    "quote_card": ("text_card", "local"),
    "talking_head": ("kling-2.1", "runway-gen3", "minimax-video-01", "local"),
    "action": ("runway-gen3", "kling-2.1", "minimax-video-01", "local"),
    "explainer": ("minimax-video-01", "hunyuan-video", "local"),
    "transition": ("local", "wan2.1"),
    "default": ("minimax-video-01", "hunyuan-video", "local"),
}

_VISUAL_TYPE_MAPPING: dict[str, str] = {
    "ai_image": "cinematic",
    "ai_video": "cinematic",
    "stock_video": "default",
    "stock_image": "default",
    "b_roll": "cinematic",
    "talking_head": "talking_head",
    "screen_recording": "default",
    "text_overlay": "text_card",
    "quote": "quote_card",
    "statistic": "stat_card",
}


def resolve_category(section: Mapping[str, Any]) -> str:
    """Resolve a script section's content category from `visual_type` or query keywords."""
    visual_type = str(section.get("visual_type") or "").strip().lower()
    if visual_type in ROUTING_RULES:
        return visual_type
    mapped = _VISUAL_TYPE_MAPPING.get(visual_type)
    if mapped:
        return mapped

    query = str(section.get("visual_query") or section.get("prompt") or "").lower()
    if any(kw in query for kw in ("nature", "landscape", "ocean", "forest", "sunset")):
        return "nature"
    if any(kw in query for kw in ("product", "review", "unbox")):
        return "product"
    if any(kw in query for kw in ("title", "intro")):
        return "title_card"
    if any(kw in query for kw in ("abstract", "geometric", "pattern")):
        return "abstract"
    if any(kw in query for kw in ("action", "sport", "fast", "dynamic")):
        return "action"
    return "default"


# Executor signature: (spec, prompt, duration_s, output_path, source_image_path) -> Path | ModelExecutionReceipt
ModelExecutor = Callable[[ModelAliasSpec, str, float, Path, Path | None], Path | ModelExecutionReceipt]


def _normalize_sections(sections: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Assign deterministic section_number IDs once before scheduling and reject duplicates."""
    normalized: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for idx, section in enumerate(sections):
        raw_id = section.get("section_number")
        if raw_id is None:
            sec_id = idx
        else:
            if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                try:
                    sec_id = int(raw_id)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"invalid section_number {raw_id!r} at position {idx}") from exc
            else:
                sec_id = raw_id
        if sec_id < 0:
            raise ValueError(f"section_number must be non-negative, got {sec_id}")
        if sec_id in seen_ids:
            raise ValueError(f"duplicate section_number {sec_id} in batch")
        seen_ids.add(sec_id)
        item = dict(section)
        item["section_number"] = sec_id
        normalized.append(item)
    return normalized


def build_director_executors(
    settings: Settings | None = None,
    *,
    budget: CostBudget | None = None,
    canvas: tuple[int, int] = (1080, 1920),
    fps: int = 30,
) -> dict[str, ModelExecutor]:
    """Connect real Studio executors for local and configured paid providers."""
    cfg = settings if settings is not None else get_settings()
    w, h = canvas
    executors: dict[str, ModelExecutor] = {}

    def _local_executor(
        spec: ModelAliasSpec, prompt: str, duration_s: float, out_path: Path, source_img: Path | None
    ) -> ModelExecutionReceipt:
        from video_studio.director.expand_shots import animate_still_ken_burns
        from video_studio.providers.offline import ProceduralMediaProvider

        with tempfile.TemporaryDirectory(prefix="vs-router-local-") as scratch:
            img_path = source_img
            if img_path is None:
                res = ProceduralMediaProvider().fetch(prompt or "scene", 0, Path(scratch), w, h)
                img_path = res.path
            animate_still_ken_burns(img_path, out_path, duration_s=duration_s, canvas=canvas, fps=fps)
        return ModelExecutionReceipt(path=out_path, actual_usd=0.0)

    executors["local"] = _local_executor

    if cfg.openai_api_key:

        def _openai_executor(
            spec: ModelAliasSpec, prompt: str, duration_s: float, out_path: Path, source_img: Path | None
        ) -> ModelExecutionReceipt:
            from video_studio.director.expand_shots import animate_still_ken_burns
            from video_studio.providers.openai_images import OpenAIImageProvider

            prov = OpenAIImageProvider(
                cfg.openai_api_key,
                model=cfg.openai_image_model,
                quality=cfg.openai_image_quality,
            )
            with tempfile.TemporaryDirectory(prefix="vs-router-openai-") as scratch:
                res = prov.fetch(prompt or "scene", 0, Path(scratch), w, h)
                animate_still_ken_burns(res.path, out_path, duration_s=duration_s, canvas=canvas, fps=fps)
            est = prov.estimate_cost(f"{w}x{h}")
            return ModelExecutionReceipt(
                path=out_path, actual_usd=float(est.estimated_usd or spec.estimate_cost(duration_s))
            )

        executors["openai"] = _openai_executor

    if cfg.replicate_api_token:

        def _replicate_executor(
            spec: ModelAliasSpec, prompt: str, duration_s: float, out_path: Path, source_img: Path | None
        ) -> ModelExecutionReceipt:
            from video_studio.providers.replicate import ReplicateVideoProvider

            with ReplicateVideoProvider(
                cfg.replicate_api_token,
                model=spec.model_id,
                price_usd=spec.estimate_cost(duration_s),
                budget=budget,
            ) as prov:
                with tempfile.TemporaryDirectory(prefix="vs-router-rep-") as scratch:
                    res = prov.fetch(prompt or "scene", 0, Path(scratch), w, h)
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(res.path, out_path)
            return ModelExecutionReceipt(path=out_path, actual_usd=spec.estimate_cost(duration_s))

        executors["replicate"] = _replicate_executor

    if cfg.fal_api_key:

        def _fal_executor(
            spec: ModelAliasSpec, prompt: str, duration_s: float, out_path: Path, source_img: Path | None
        ) -> ModelExecutionReceipt:
            from video_studio.providers.fal import FalVideoProvider

            with FalVideoProvider(cfg.fal_api_key, model=spec.model_id, budget=budget) as prov:
                with tempfile.TemporaryDirectory(prefix="vs-router-fal-") as scratch:
                    res = prov.fetch(prompt or "scene", 0, Path(scratch), w, h)
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(res.path, out_path)
            return ModelExecutionReceipt(path=out_path, actual_usd=spec.estimate_cost(duration_s))

        executors["fal"] = _fal_executor

    return executors


class SectionModelRouter:
    """Routes sections to models by content category, estimates batch cost, and executes with fallback."""

    def __init__(
        self,
        *,
        preferred_provider: str | None = None,
        available_providers: Sequence[str] | None = None,
        max_cost_per_video: float | None = None,
        routing_rules: Mapping[str, Sequence[str]] | None = None,
        allow_local_fallback: bool = True,
    ) -> None:
        self.preferred_provider = preferred_provider.lower() if preferred_provider else None
        # Respect an explicit empty list ([]) rather than treating it as None.
        self.available_providers = (
            frozenset(p.lower() for p in available_providers) if available_providers is not None else None
        )
        self.max_cost_per_video = max_cost_per_video
        self.routing_rules: dict[str, tuple[str, ...]] = {
            k: tuple(v) for k, v in (routing_rules or ROUTING_RULES).items()
        }
        self.allow_local_fallback = allow_local_fallback

    def candidates_for(self, category: str) -> list[ModelAliasSpec]:
        """Ordered candidate `ModelAliasSpec` list for `category`, applying provider preference & availability."""
        raw_aliases = list(self.routing_rules.get(category, self.routing_rules["default"]))
        if self.allow_local_fallback and "local" not in raw_aliases:
            raw_aliases.append("local")

        specs = [MODEL_REGISTRY[a] for a in raw_aliases if a in MODEL_REGISTRY]
        if self.available_providers is not None:
            specs = [
                s
                for s in specs
                if s.provider in self.available_providers or (self.allow_local_fallback and s.provider == "local")
            ]
        if self.preferred_provider:
            preferred = [s for s in specs if s.provider == self.preferred_provider]
            others = [s for s in specs if s.provider != self.preferred_provider]
            specs = preferred + others
        if not specs and self.allow_local_fallback:
            return [MODEL_REGISTRY["local"]]
        return specs

    def select_model(self, category: str) -> ModelAliasSpec:
        """Pick the highest-priority available model for `category`."""
        candidates = self.candidates_for(category)
        if not candidates:
            raise ValueError(f"No available model for category {category!r}")
        return candidates[0]

    def estimate_batch(
        self,
        sections: Sequence[Mapping[str, Any]],
        *,
        max_cost_usd: float | None = None,
    ) -> dict[str, Any]:
        """Compute per-section routing and estimated USD cost for a batch of sections."""
        normalized = _normalize_sections(sections)
        cap = max_cost_usd if max_cost_usd is not None else self.max_cost_per_video
        per_section: list[dict[str, Any]] = []
        total = 0.0
        category_counts: dict[str, int] = {}

        for section in normalized:
            category = resolve_category(section)
            spec = self.select_model(category)
            duration_s = max(0.5, float(section.get("duration", 5.0)))
            cost = spec.estimate_cost(duration_s)
            total += cost
            category_counts[category] = category_counts.get(category, 0) + 1
            per_section.append(
                {
                    "section_number": section["section_number"],
                    "category": category,
                    "model": spec.alias,
                    "model_id": spec.model_id,
                    "provider": spec.provider,
                    "license": spec.license,
                    "duration": duration_s,
                    "estimated_cost_usd": round(cost, 4),
                }
            )

        total_rounded = round(total, 4)
        return {
            "sections": per_section,
            "total_usd": total_rounded,
            "max_cost_usd": cap,
            "within_budget": (cap is None) or (total_rounded <= cap),
            "model_count": len({s["model"] for s in per_section}),
            "category_counts": category_counts,
        }

    def generate_section(
        self,
        section: Mapping[str, Any],
        output_dir: Path,
        *,
        executors: Mapping[str, ModelExecutor] | None = None,
        allowed_source_root: Path | None = None,
        budget: CostBudget | None = None,
        budget_lock: threading.Lock | None = None,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Generate a clip for one section, reserving spend before every attempt and settling from receipts."""
        category = resolve_category(section)
        candidates = self.candidates_for(category)
        section_idx = int(section.get("section_number", 0))
        prompt = str(section.get("visual_query") or section.get("prompt") or section.get("narration") or "")
        duration_s = max(0.5, float(section.get("duration", 5.0)))
        raw_img = section.get("source_image_path")
        source_image: Path | None = None
        if raw_img is not None and str(raw_img).strip():
            try:
                source_image = require_regular_file(
                    raw_img, allowed_root=allowed_source_root, label="source_image_path"
                )
            except PathGuardError as exc:
                raise ValueError(f"invalid source_image_path for section {section_idx}: {exc}") from exc

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"section_{section_idx:03d}.mp4"
        active_executors = executors if executors is not None else build_director_executors(settings, budget=budget)

        attempts: list[dict[str, Any]] = []
        last_error: Exception | None = None
        for spec in candidates:
            executor = active_executors.get(spec.alias) or active_executors.get(spec.provider)
            if executor is None:
                attempts.append({"model": spec.alias, "status": "skipped", "reason": "no executor registered"})
                continue

            attempt_est = spec.estimate_cost(duration_s)
            reservation = None
            if budget is not None and attempt_est > 0.0:
                try:
                    if budget_lock is not None:
                        with budget_lock:
                            reservation = budget.reserve(
                                attempt_est,
                                what=f"router:section_{section_idx}:{spec.alias}",
                                provider=spec.provider,
                                model=spec.model_id,
                            )
                    else:
                        reservation = budget.reserve(
                            attempt_est,
                            what=f"router:section_{section_idx}:{spec.alias}",
                            provider=spec.provider,
                            model=spec.model_id,
                        )
                except BudgetCapExceeded as exc:
                    last_error = exc
                    attempts.append(
                        {
                            "model": spec.alias,
                            "status": "budget_denied",
                            "reason": str(exc),
                            "estimated_usd": attempt_est,
                        }
                    )
                    continue

            try:
                img_arg = source_image if (source_image is not None and spec.supports_i2v) else None
                raw_result = executor(spec, prompt, duration_s, output_path, img_arg)
                if isinstance(raw_result, ModelExecutionReceipt):
                    result_path = raw_result.path
                    settled_usd = attempt_est if raw_result.actual_usd is None else float(raw_result.actual_usd)
                    req_id = raw_result.provider_request_id
                else:
                    result_path = Path(raw_result)
                    settled_usd = attempt_est
                    req_id = None
                if reservation is not None and budget is not None:
                    if budget_lock is not None:
                        with budget_lock:
                            budget.settle(reservation, settled_usd, provider_request_id=req_id)
                    else:
                        budget.settle(reservation, settled_usd, provider_request_id=req_id)
                return {
                    "path": str(result_path),
                    "section_index": section_idx,
                    "type": "local_video" if spec.provider == "local" else "ai_video",
                    "source": f"{spec.provider}/{spec.alias}",
                    "model_id": spec.model_id,
                    "license": spec.license,
                    "category": category,
                    "used_i2v": img_arg is not None,
                    "cost": round(settled_usd, 6),
                    "provider_request_id": req_id,
                    "fallbacks": attempts,
                }
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                charged_on_fail = 0.0
                if reservation is not None and budget is not None:
                    # Definitive pre-billing rejection releases; ambiguous/provider error stays fail-closed (uncertain).
                    non_retryable_pre_bill = isinstance(exc, ProviderError) and not exc.retryable
                    if budget_lock is not None:
                        with budget_lock:
                            if non_retryable_pre_bill:
                                budget.release(reservation, note=str(exc)[:100])
                            else:
                                budget.mark_uncertain(reservation, note=str(exc)[:100])
                                charged_on_fail = attempt_est
                    else:
                        if non_retryable_pre_bill:
                            budget.release(reservation, note=str(exc)[:100])
                        else:
                            budget.mark_uncertain(reservation, note=str(exc)[:100])
                            charged_on_fail = attempt_est
                attempts.append(
                    {
                        "model": spec.alias,
                        "status": "failed",
                        "reason": str(exc),
                        "charged_usd": round(charged_on_fail, 6),
                    }
                )
                log.warning(
                    "model_router: section %d model %s failed (%s); trying next candidate",
                    section_idx,
                    spec.alias,
                    exc,
                )

        if isinstance(last_error, BudgetCapExceeded):
            raise last_error
        raise RuntimeError(f"All candidate models failed for section {section_idx} ({category}): {last_error}")

    def generate_batch(
        self,
        sections: Sequence[Mapping[str, Any]],
        output_dir: Path,
        *,
        executors: Mapping[str, ModelExecutor] | None = None,
        parallel: bool = True,
        max_workers: int = 3,
        max_cost_usd: float | None = None,
        budget: CostBudget | None = None,
        allowed_source_root: Path | None = None,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Estimate and generate clips for all sections, reserving budget per attempt and rejecting duplicate IDs."""
        normalized = _normalize_sections(sections)
        estimate = self.estimate_batch(normalized, max_cost_usd=max_cost_usd)
        cap = estimate["max_cost_usd"]
        if not estimate["within_budget"]:
            raise ValueError(
                f"Estimated batch cost (${estimate['total_usd']:.4f}) exceeds max_cost_usd "
                f"(${estimate['max_cost_usd']:.4f})"
            )

        active_budget = budget
        if active_budget is None:
            effective_cap = float(cap) if cap is not None else 1_000_000.0
            active_budget = CostBudget(max_usd=effective_cap, provider="model_router", model="batch")
        budget_lock = threading.Lock()
        active_executors = (
            executors if executors is not None else build_director_executors(settings, budget=active_budget)
        )

        results: list[dict[str, Any]] = []
        if not parallel or len(normalized) <= 1:
            for section in normalized:
                results.append(
                    self.generate_section(
                        section,
                        output_dir,
                        executors=active_executors,
                        allowed_source_root=allowed_source_root,
                        budget=active_budget,
                        budget_lock=budget_lock,
                        settings=settings,
                    )
                )
        else:
            with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
                futures = [
                    pool.submit(
                        self.generate_section,
                        s,
                        output_dir,
                        executors=active_executors,
                        allowed_source_root=allowed_source_root,
                        budget=active_budget,
                        budget_lock=budget_lock,
                        settings=settings,
                    )
                    for s in normalized
                ]
                for fut in as_completed(futures):
                    results.append(fut.result())

        results.sort(key=lambda r: r["section_index"])
        # Account for settled receipts plus any fail-closed uncertain reservations without double-counting.
        settled_total = round(sum(float(r["cost"]) for r in results), 6)
        actual_total = round(float(active_budget.committed_usd), 6)
        return {
            "clips": results,
            "estimate": estimate,
            "actual_cost_usd": actual_total,
            "settled_cost_usd": settled_total,
            "budget_uncertain_usd": round(float(active_budget.reserved_usd), 6),
        }
