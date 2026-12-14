"""Dry-run job estimation for POST /v1/jobs/estimate.

Computes quota availability, expected duration, and provider cost estimates strictly from the request,
template/plan settings, and provider pricing configuration already present in Settings. Whenever unit
pricing data is missing for an active paid provider (or scene count is not known ahead of generation),
``estimated_usd`` is returned as ``None`` together with an explicit ``reason`` (and configured caps in
``max_usd`` when available).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from video_studio.audio import GAP_MS
from video_studio.caption_pipeline import CaptionOptions
from video_studio.config import Settings
from video_studio.pipeline import AI_MEDIA_PROVIDERS, ESPEAK_BASE_WPM, resolve_visuals, uses_director
from video_studio.providers.offline import DeterministicScriptProvider
from video_studio.quotas import Plan, Usage, check_admission
from video_studio.research import unresearched_medical
from video_studio.script_text import parse_script
from video_studio.templates import Template, get_template
from video_studio.usage import ESTIMATED_VIDEO_SECONDS


class QuotaEstimateOut(BaseModel):
    plan: str
    allowed: bool
    reason: str | None = None
    retry_after_s: int | None = None
    render_seconds_used: int
    monthly_render_seconds: int
    render_seconds_remaining: int
    jobs_running: int
    max_concurrent_jobs: int
    max_video_seconds: int


class DurationEstimateOut(BaseModel):
    expected_seconds: float | None
    scenes: int | None
    basis: str


class ComponentCostOut(BaseModel):
    provider: str
    estimated_usd: float | None
    max_usd: float | None
    reason: str | None = None


class CostEstimateOut(BaseModel):
    estimated_usd: float | None
    max_usd: float | None
    reason: str | None = None
    breakdown: dict[str, ComponentCostOut]


class JobEstimateOut(BaseModel):
    resolved: dict[str, Any]
    quota: QuotaEstimateOut
    duration: DurationEstimateOut
    cost: CostEstimateOut


def _estimate_duration(
    *,
    kind: str,
    topic: str | None,
    script: str | None,
    speed: float | None,
    template_id: str,
    template_obj: Template | None = None,
    plan: Plan,
    settings: Settings,
    use_director: bool,
    upload_duration_ms: int | None,
) -> DurationEstimateOut:
    if kind == "upload":
        if upload_duration_ms is None:
            return DurationEstimateOut(expected_seconds=None, scenes=None, basis="uploaded video duration unavailable")
        secs = round(min(upload_duration_ms / 1000.0, float(plan.max_video_seconds)), 2)
        return DurationEstimateOut(
            expected_seconds=secs,
            scenes=None,
            basis=f"uploaded video ({upload_duration_ms / 1000.0:.2f}s, capped at plan max {plan.max_video_seconds}s)",
        )

    tpl = template_obj if template_obj is not None else get_template(template_id)
    if kind == "voiceover":
        if upload_duration_ms is None:
            return DurationEstimateOut(expected_seconds=None, scenes=None, basis="voiceover duration unavailable")
        total_s = (upload_duration_ms + tpl.tail_ms) / 1000.0
        secs = round(min(total_s, float(plan.max_video_seconds)), 2)
        return DurationEstimateOut(
            expected_seconds=secs,
            scenes=None,
            basis=(
                f"voiceover ({upload_duration_ms / 1000.0:.2f}s + {tpl.tail_ms}ms template tail, "
                f"capped at plan max {plan.max_video_seconds}s)"
            ),
        )

    wpm = (ESPEAK_BASE_WPM * speed) if speed is not None else float(tpl.tts_words_per_minute)
    if kind == "script" and script is not None:
        parsed = parse_script(script)
        words = sum(len(line.text.split()) for line in parsed.lines)
        pauses_ms = (
            parsed.lead_ms
            + sum(line.pause_ms for line in parsed.lines)
            + GAP_MS * max(0, len(parsed.lines) - 1)
            + tpl.tail_ms
        )
        speech_ms = (words / wpm) * 60_000.0
        secs = round(min((speech_ms + pauses_ms) / 1000.0, float(plan.max_video_seconds)), 2)
        scenes = len(parsed.notes)
        return DurationEstimateOut(
            expected_seconds=secs,
            scenes=scenes,
            basis=(
                f"script ({words} words at {wpm:g} wpm across {scenes} scenes + {pauses_ms}ms pauses/tail, "
                f"capped at plan max {plan.max_video_seconds}s)"
            ),
        )

    if not use_director and settings.script_provider == "deterministic" and topic:
        generated = DeterministicScriptProvider().generate(topic)
        words = sum(len(s.split()) for s in generated.sentences)
        pauses_ms = GAP_MS * max(0, len(generated.sentences) - 1) + tpl.tail_ms
        speech_ms = (words / wpm) * 60_000.0
        secs = round(min((speech_ms + pauses_ms) / 1000.0, float(plan.max_video_seconds)), 2)
        scenes = len(generated.sentences)
        return DurationEstimateOut(
            expected_seconds=secs,
            scenes=scenes,
            basis=(
                f"deterministic script ({words} words at {wpm:g} wpm across {scenes} scenes + {pauses_ms}ms "
                f"pauses/tail, capped at plan max {plan.max_video_seconds}s)"
            ),
        )

    typical_s = float(min(plan.max_video_seconds, ESTIMATED_VIDEO_SECONDS))
    return DurationEstimateOut(
        expected_seconds=typical_s,
        scenes=None,
        basis=(
            f"plan-clamped typical video length (min(plan.max_video_seconds={plan.max_video_seconds}s, "
            f"ESTIMATED_VIDEO_SECONDS={ESTIMATED_VIDEO_SECONDS}s)); exact duration depends on generated script"
        ),
    )


def _estimate_tts(
    kind: str,
    voice: str | None,
    settings: Settings,
    *,
    script: str | None = None,
    custom_voice_engine: tuple[str, str | None] | None = None,
) -> ComponentCostOut:
    if kind in ("upload", "voiceover"):
        return ComponentCostOut(provider=kind, estimated_usd=0.0, max_usd=0.0)
    if voice and voice.startswith("voicebox:"):
        return ComponentCostOut(provider="voicebox", estimated_usd=0.0, max_usd=0.0)

    eff_model: str | None = None
    eff_voice: str | None = voice
    if voice and voice.startswith("custom:"):
        if custom_voice_engine is None:
            return ComponentCostOut(
                provider="voice_studio",
                estimated_usd=None,
                max_usd=None,
                reason="custom voice narration engine could not be resolved",
            )
        eff_provider, eff_model = custom_voice_engine
        eff_voice = None
        if eff_provider in ("voicebox", "voice_studio", "espeak", "kokoro"):
            return ComponentCostOut(provider=eff_provider, estimated_usd=0.0, max_usd=0.0)
    else:
        eff_provider = settings.tts_provider
        if eff_provider in ("espeak", "kokoro"):
            return ComponentCostOut(provider=eff_provider, estimated_usd=0.0, max_usd=0.0)

    from video_studio.provider_materialize import estimate_provider_cost_usd
    from video_studio.render_spec import ProviderRef

    if kind == "script" and script is not None:
        parsed = parse_script(script)
        spoken_text = "".join(parsed.sentences)
        if not spoken_text.strip():
            return ComponentCostOut(provider=eff_provider, estimated_usd=0.0, max_usd=0.0)
        est_usd = estimate_provider_cost_usd(
            "tts",
            ProviderRef(kind="tts", name=eff_provider, model=eff_model, prompt=spoken_text, voice=eff_voice),
            settings,
        )
        if est_usd is not None:
            rounded = round(float(est_usd), 6)
            return ComponentCostOut(provider=eff_provider, estimated_usd=rounded, max_usd=rounded)
        return ComponentCostOut(
            provider=eff_provider,
            estimated_usd=None,
            max_usd=None,
            reason=f"no unit pricing configured for TTS provider {eff_provider!r}",
        )

    unit_probe = estimate_provider_cost_usd(
        "tts",
        ProviderRef(kind="tts", name=eff_provider, model=eff_model, prompt="x", voice=eff_voice),
        settings,
    )
    if unit_probe == 0.0:
        return ComponentCostOut(provider=eff_provider, estimated_usd=0.0, max_usd=0.0)
    if unit_probe is not None:
        return ComponentCostOut(
            provider=eff_provider,
            estimated_usd=None,
            max_usd=None,
            reason=(
                "character count unknown until script is finalized "
                f"(unit rate ~${unit_probe:.6f}/char for {eff_provider!r})"
            ),
        )
    return ComponentCostOut(
        provider=eff_provider,
        estimated_usd=None,
        max_usd=None,
        reason=f"no unit pricing configured for TTS provider {eff_provider!r}",
    )


def _estimate_media(
    kind: str,
    visuals_used: str,
    scenes: int | None,
    settings: Settings,
    *,
    template_id: str = "bold",
    visual_style: str | None = None,
    quality_tier: str | None = None,
) -> ComponentCostOut:
    if kind == "upload":
        return ComponentCostOut(provider="upload", estimated_usd=0.0, max_usd=0.0)
    if visuals_used == "stock":
        prov = settings.media_provider if settings.media_provider not in AI_MEDIA_PROVIDERS else "stock"
        return ComponentCostOut(provider=prov, estimated_usd=0.0, max_usd=0.0)

    if settings.media_provider == "openrouter_image":
        if not settings.openrouter_api_key:
            return ComponentCostOut(
                provider="openrouter_image",
                estimated_usd=None,
                max_usd=settings.openrouter_image_max_usd_per_job,
                reason="VS_OPENROUTER_API_KEY is not configured; per-image price is unavailable",
            )
        cap = settings.openrouter_image_max_usd_per_job
        max_u = round(min(scenes * settings.openrouter_image_max_usd_per_image, cap), 6) if scenes is not None else cap
        return ComponentCostOut(
            provider="openrouter_image",
            estimated_usd=None,
            max_usd=max_u,
            reason=(
                "OpenRouter image unit price is read from the model endpoint at runtime; "
                "bounded by VS_OPENROUTER_IMAGE_MAX_USD_PER_IMAGE and VS_OPENROUTER_IMAGE_MAX_USD_PER_JOB"
            ),
        )

    if settings.media_provider == "dalle":
        if not settings.openai_api_key:
            return ComponentCostOut(
                provider="dalle",
                estimated_usd=None,
                max_usd=None,
                reason="VS_OPENAI_API_KEY is not configured; per-image price is unavailable",
            )
        from video_studio.providers.openai_images import OpenAIImageProvider

        tpl = get_template(template_id)
        w, h = tpl.canvas
        est = OpenAIImageProvider(
            "pricing",
            model=settings.openai_image_model,
            quality=settings.openai_image_quality,
        ).estimate_cost(f"{w}x{h}")
        if est.estimated_usd is None:
            return ComponentCostOut(
                provider="dalle",
                estimated_usd=None,
                max_usd=None,
                reason=est.reason
                or f"no unit pricing configured for OpenAI image model {settings.openai_image_model!r}",
            )
        if scenes is None:
            return ComponentCostOut(
                provider="dalle",
                estimated_usd=None,
                max_usd=None,
                reason="scene count is unknown until the script is generated",
            )
        raw = round(scenes * est.estimated_usd, 6)
        return ComponentCostOut(provider="dalle", estimated_usd=raw, max_usd=raw)

    prefer_fal = bool(settings.fal_api_key) and (visual_style is not None or quality_tier is not None)
    if settings.replicate_api_token and not prefer_fal:
        cap = settings.replicate_max_usd_per_job
        if scenes is None:
            return ComponentCostOut(
                provider="replicate",
                estimated_usd=None,
                max_usd=cap,
                reason="scene count is unknown until the script is generated; capped by VS_REPLICATE_MAX_USD_PER_JOB",
            )
        video_n = min(scenes, settings.replicate_video_scenes)
        raw = scenes * settings.replicate_image_price_usd + video_n * settings.replicate_video_price_usd
        return ComponentCostOut(provider="replicate", estimated_usd=round(min(raw, cap), 6), max_usd=cap)

    if settings.fal_api_key:
        from video_studio.providers.fal import _fit_size
        from video_studio.visual_styles import resolve_quality_tier

        tier_spec = resolve_quality_tier(settings, quality_tier)
        cap = tier_spec.max_usd_per_job
        if scenes is None:
            return ComponentCostOut(
                provider="fal",
                estimated_usd=None,
                max_usd=cap,
                reason="scene count is unknown until the script is generated; capped by VS_FAL_MAX_USD_PER_JOB",
            )
        video_n = min(scenes, settings.fal_video_scenes)
        image_n = max(0, scenes - video_n)
        img_unit = tier_spec.image_price_per_megapixel_usd
        vid_unit = tier_spec.video_price_usd
        if (image_n > 0 and img_unit is None) or (video_n > 0 and vid_unit is None):
            return ComponentCostOut(
                provider="fal",
                estimated_usd=None,
                max_usd=cap,
                reason=(
                    f"no unit pricing configured in settings for fal.ai tier {tier_spec.id!r}; "
                    "capped by VS_FAL_MAX_USD_PER_JOB"
                ),
            )
        tpl = get_template(template_id)
        rw, rh = _fit_size(*tpl.canvas)
        mp = (rw * rh) / 1_000_000.0
        raw = image_n * (img_unit or 0.0) * mp + video_n * (vid_unit or 0.0)
        return ComponentCostOut(provider="fal", estimated_usd=round(min(raw, cap), 6), max_usd=cap)

    return ComponentCostOut(
        provider="stock",
        estimated_usd=0.0,
        max_usd=0.0,
        reason="no AI media provider key configured; falls back to free stock",
    )


def _aggregate_costs(breakdown: dict[str, ComponentCostOut]) -> CostEstimateOut:
    unknown_reasons = [f"{name}: {item.reason}" for name, item in breakdown.items() if item.estimated_usd is None]
    if unknown_reasons:
        estimated_usd: float | None = None
        reason: str | None = "; ".join(unknown_reasons)
    else:
        estimated_usd = round(sum(item.estimated_usd or 0.0 for item in breakdown.values()), 6)
        reason = None

    if all(item.max_usd is not None for item in breakdown.values()):
        max_usd: float | None = round(sum(item.max_usd or 0.0 for item in breakdown.values()), 6)
    else:
        max_usd = None
    return CostEstimateOut(estimated_usd=estimated_usd, max_usd=max_usd, reason=reason, breakdown=breakdown)


def estimate_job_plan(
    *,
    topic: str | None,
    template: str,
    script: str | None,
    voice: str | None,
    speed: float | None,
    visuals: str | None,
    source_upload_id: Any,
    voiceover_upload_id: Any,
    captions: CaptionOptions | None,
    caption_style: str | None,
    settings: Settings,
    plan: Plan,
    usage: Usage,
    now: datetime,
    anchor_day: int,
    upload_duration_ms: int | None = None,
    preset_snapshot: dict | None = None,
    brand_kit_snapshot: dict | None = None,
    channel_snapshot: dict | None = None,
    template_obj: Template | None = None,
    visual_style: str | None = None,
    quality_tier: str | None = None,
    custom_voice_engine: tuple[str, str | None] | None = None,
) -> JobEstimateOut:
    """Compute a dry-run estimate of quota, expected duration, and provider cost."""
    if source_upload_id is not None:
        kind = "upload"
    elif voiceover_upload_id is not None:
        kind = "voiceover"
    elif script is not None:
        kind = "script"
    else:
        kind = "topic"

    use_director = kind == "topic" and uses_director(settings) and caption_style is None
    vchoice = resolve_visuals(settings, visuals) if kind != "upload" else None
    visuals_used = vchoice.used if vchoice is not None else "upload"

    duration = _estimate_duration(
        kind=kind,
        topic=topic,
        script=script,
        speed=speed,
        template_id=template,
        template_obj=template_obj,
        plan=plan,
        settings=settings,
        use_director=use_director,
        upload_duration_ms=upload_duration_ms,
    )

    requested_ms = round(duration.expected_seconds * 1000) if duration.expected_seconds is not None else 0
    decision = check_admission(plan, usage, now, anchor_day=anchor_day, requested_ms=requested_ms)
    quota = QuotaEstimateOut(
        plan=plan.name,
        allowed=decision.allowed,
        reason=decision.reason,
        retry_after_s=decision.retry_after_s,
        render_seconds_used=usage.render_seconds_used,
        monthly_render_seconds=plan.monthly_render_seconds,
        render_seconds_remaining=max(0, plan.monthly_render_seconds - usage.render_seconds_used),
        jobs_running=usage.jobs_running,
        max_concurrent_jobs=plan.max_concurrent_jobs,
        max_video_seconds=plan.max_video_seconds,
    )

    breakdown: dict[str, ComponentCostOut] = {}
    if use_director:
        breakdown["director"] = ComponentCostOut(
            provider="director",
            estimated_usd=None,
            max_usd=settings.director_max_usd_per_job,
            reason=(
                "director pipeline runs dynamic LLM, vision and media stages with no fixed price; "
                "capped by VS_DIRECTOR_MAX_USD_PER_JOB"
            ),
        )
        breakdown["tts"] = _estimate_tts(
            kind,
            voice,
            settings,
            script=script,
            custom_voice_engine=custom_voice_engine,
        )
    else:
        if kind == "upload":
            opts = captions or CaptionOptions()
            if opts.hook_title and not opts.hook_text and settings.script_provider != "deterministic":
                breakdown["script"] = ComponentCostOut(
                    provider=settings.script_provider,
                    estimated_usd=None,
                    max_usd=None,
                    reason=(
                        f"no unit pricing configured in settings for script provider "
                        f"{settings.script_provider!r} (hook title)"
                    ),
                )
            else:
                breakdown["script"] = ComponentCostOut(provider="none", estimated_usd=0.0, max_usd=0.0)
        elif kind in ("script", "voiceover"):
            breakdown["script"] = ComponentCostOut(
                provider="custom" if kind == "script" else "voiceover",
                estimated_usd=0.0,
                max_usd=0.0,
            )
        elif settings.script_provider == "deterministic":
            breakdown["script"] = ComponentCostOut(provider="deterministic", estimated_usd=0.0, max_usd=0.0)
        else:
            model = (
                settings.openrouter_model
                if settings.script_provider == "openrouter"
                else (settings.llm_model or "configured")
            )
            breakdown["script"] = ComponentCostOut(
                provider=settings.script_provider,
                estimated_usd=None,
                max_usd=None,
                reason=(
                    f"no unit pricing configured in settings for script provider {settings.script_provider!r} ({model})"
                ),
            )

        breakdown["media"] = _estimate_media(
            kind,
            visuals_used,
            duration.scenes,
            settings,
            template_id=template,
            visual_style=visual_style,
            quality_tier=quality_tier,
        )
        breakdown["tts"] = _estimate_tts(
            kind,
            voice,
            settings,
            script=script,
            custom_voice_engine=custom_voice_engine,
        )

        if (
            kind == "upload"
            or settings.metadata_llm == "off"
            or settings.metadata_max_usd_per_job == 0
            or settings.script_provider == "deterministic"
        ):
            breakdown["metadata"] = ComponentCostOut(
                provider="none" if kind == "upload" else "deterministic", estimated_usd=0.0, max_usd=0.0
            )
        else:
            breakdown["metadata"] = ComponentCostOut(
                provider=settings.script_provider,
                estimated_usd=None,
                max_usd=settings.metadata_max_usd_per_job,
                reason=(
                    "no unit pricing configured in settings for metadata LLM call; "
                    "capped by VS_METADATA_MAX_USD_PER_JOB"
                ),
            )

        if kind == "topic" and settings.research != "off" and settings.script_provider == "openrouter":
            needs_research = settings.research == "on" or bool(unresearched_medical([topic or ""]))
            if needs_research:
                breakdown["research"] = ComponentCostOut(
                    provider="openrouter",
                    estimated_usd=None,
                    max_usd=settings.research_max_usd_per_job,
                    reason="research uses dynamic LLM calls with no fixed price; capped by VS_RESEARCH_MAX_USD_PER_JOB",
                )
            else:
                breakdown["research"] = ComponentCostOut(provider="none", estimated_usd=0.0, max_usd=0.0)
        else:
            breakdown["research"] = ComponentCostOut(provider="none", estimated_usd=0.0, max_usd=0.0)

    from video_studio.visual_styles import resolve_quality_tier

    tier_spec = resolve_quality_tier(settings, quality_tier, plan_name=plan.name) if kind != "upload" else None
    resolved: dict[str, Any] = {
        "kind": kind,
        "template": template,
        "pipeline": "director" if use_director else "legacy",
        "visuals": visuals_used,
        "visuals_warning": vchoice.warning if vchoice is not None else None,
        "visual_style": visual_style,
        "quality_tier": tier_spec.id
        if (tier_spec is not None and (quality_tier is not None or visual_style is not None or settings.fal_api_key))
        else quality_tier,
        "fal_image_model": tier_spec.image_model
        if (tier_spec is not None and (quality_tier is not None or visual_style is not None or settings.fal_api_key))
        else None,
        "fal_video_model": tier_spec.video_model
        if (tier_spec is not None and (quality_tier is not None or visual_style is not None or settings.fal_api_key))
        else None,
        "voice": voice,
        "speed": speed,
        "preset": preset_snapshot,
        "brand_kit": brand_kit_snapshot,
        "channel": channel_snapshot,
    }
    return JobEstimateOut(
        resolved=resolved,
        quota=quota,
        duration=duration,
        cost=_aggregate_costs(breakdown),
    )
