"""Multi-model section router and batch cost estimator (G68).

Routes each script section to an ordered preference list of commercial video/image models
by content category, supports legacy Aividio model aliases, estimates per-section and batch
cost before spending, and falls back gracefully down the preference list to local generation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_studio.path_guard import PathGuardError, require_regular_file

log = logging.getLogger(__name__)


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
        if self.provider == "local" or self.unit_price_usd <= 0.0:
            return 0.0
        if self.unit == "second":
            return round(max(1.0, float(duration_s)) * self.unit_price_usd, 4)
        return round(self.unit_price_usd, 4)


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
    # OpenAI direct image
    "dalle-3": ModelAliasSpec(
        alias="dalle-3",
        provider="openai",
        model_id="dall-e-3",
        license="Commercial API (OpenAI DALL-E 3)",
        supports_i2v=False,
        unit_price_usd=0.08,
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


# Executor signature: (spec, prompt, duration_s, output_path, source_image_path) -> Path
ModelExecutor = Callable[[ModelAliasSpec, str, float, Path, Path | None], Path]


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
        self.available_providers = frozenset(p.lower() for p in available_providers) if available_providers else None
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
        cap = max_cost_usd if max_cost_usd is not None else self.max_cost_per_video
        per_section: list[dict[str, Any]] = []
        total = 0.0
        category_counts: dict[str, int] = {}

        for idx, section in enumerate(sections):
            category = resolve_category(section)
            spec = self.select_model(category)
            duration_s = max(0.5, float(section.get("duration", 5.0)))
            cost = spec.estimate_cost(duration_s)
            total += cost
            category_counts[category] = category_counts.get(category, 0) + 1
            per_section.append(
                {
                    "section_number": int(section.get("section_number", idx)),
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
        executors: Mapping[str, ModelExecutor],
        allowed_source_root: Path | None = None,
    ) -> dict[str, Any]:
        """Generate a clip for one section, falling back across candidate models on failure."""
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

        attempts: list[dict[str, str]] = []
        last_error: Exception | None = None
        for spec in candidates:
            executor = executors.get(spec.alias) or executors.get(spec.provider)
            if executor is None:
                attempts.append({"model": spec.alias, "status": "skipped", "reason": "no executor registered"})
                continue
            try:
                img_arg = source_image if (source_image is not None and spec.supports_i2v) else None
                result_path = executor(spec, prompt, duration_s, output_path, img_arg)
                return {
                    "path": str(result_path),
                    "section_index": section_idx,
                    "type": "local_video" if spec.provider == "local" else "ai_video",
                    "source": f"{spec.provider}/{spec.alias}",
                    "model_id": spec.model_id,
                    "license": spec.license,
                    "category": category,
                    "used_i2v": img_arg is not None,
                    "cost": spec.estimate_cost(duration_s),
                    "fallbacks": attempts,
                }
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                attempts.append({"model": spec.alias, "status": "failed", "reason": str(exc)})
                log.warning(
                    "model_router: section %d model %s failed (%s); trying next candidate",
                    section_idx,
                    spec.alias,
                    exc,
                )

        raise RuntimeError(f"All candidate models failed for section {section_idx} ({category}): {last_error}")

    def generate_batch(
        self,
        sections: Sequence[Mapping[str, Any]],
        output_dir: Path,
        *,
        executors: Mapping[str, ModelExecutor],
        parallel: bool = True,
        max_workers: int = 3,
        max_cost_usd: float | None = None,
    ) -> dict[str, Any]:
        """Estimate and generate clips for all sections, enforcing any configured batch cost ceiling."""
        estimate = self.estimate_batch(sections, max_cost_usd=max_cost_usd)
        if not estimate["within_budget"]:
            raise ValueError(
                f"Estimated batch cost (${estimate['total_usd']:.4f}) exceeds max_cost_usd "
                f"(${estimate['max_cost_usd']:.4f})"
            )

        results: list[dict[str, Any]] = []
        if not parallel or len(sections) <= 1:
            for section in sections:
                results.append(self.generate_section(section, output_dir, executors=executors))
        else:
            with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
                futures = [pool.submit(self.generate_section, s, output_dir, executors=executors) for s in sections]
                for fut in as_completed(futures):
                    results.append(fut.result())

        results.sort(key=lambda r: r["section_index"])
        actual_total = round(sum(float(r["cost"]) for r in results), 4)
        return {
            "clips": results,
            "estimate": estimate,
            "actual_cost_usd": actual_total,
        }
