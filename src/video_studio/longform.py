"""Long-form 16:9 orientation and duration policy per template and plan (VS-15-003).

All plan duration limits and monthly render quotas are derived strictly from the
tenant's resolved `Plan` (`usage.plan_for(tenant, settings)`) whose numbers are
recorded in `docs/DECISIONS.md`, never hard-coded per plan in this module.
9:16 short templates (`TEMPLATES`) stay unchanged.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from video_studio.pilot import SHORTS_MAX_S
from video_studio.quotas import Plan, Usage, check_admission
from video_studio.templates import TEMPLATES, Template
from video_studio.timeline import (
    LANDSCAPE_CANVAS,
    VERTICAL_CANVAS,
    CaptionStyle,
    Timeline,
    aspect_ratio_label,
    canvas_orientation,
)

DECISION_DOC_REL = "docs/DECISIONS.md"
DECISION_MARKER = "VS-15-003"
LONGFORM_ORIENTATIONS: tuple[str, ...] = ("16:9", "landscape")
SHORT_ORIENTATIONS: tuple[str, ...] = ("9:16", "vertical", "portrait")
OrientationInput = Literal["16:9", "landscape", "9:16", "vertical", "portrait"]


class LongformError(RuntimeError):
    """Base error for long-form 16:9 template/plan validation or execution."""


class LongformValidationError(ValueError):
    """Raised with HTTP 422 semantics when orientation, template, or duration violates policy."""


class LongformPlanRestrictionError(PermissionError):
    """Raised with HTTP 403 semantics when the tenant's plan does not allow long-form 16:9 jobs."""


class LongformNotFoundError(LookupError):
    """Raised with HTTP 404 semantics for unknown or cross-tenant long-form resources."""


# Built-in 16:9 long-form templates. None of these hard-code a plan duration limit:
# `max_duration_s=None` defers to the tenant's `Plan.max_video_seconds` from `docs/DECISIONS.md`.
LONGFORM_TEMPLATES: dict[str, Template] = {
    tpl.id: tpl
    for tpl in (
        Template(
            id="landscape-explainer",
            name="Landscape Explainer (16:9)",
            description=(
                "Widescreen 16:9 1920x1080 long-form explainer with lower-third captions, "
                "measured push/pull camera moves, and steady 160 wpm narration."
            ),
            canvas=LANDSCAPE_CANVAS,
            caption_style=CaptionStyle(
                font_size=48,
                text_color="#FFFFFF",
                stroke_color="#000000",
                stroke_width=4,
                box_color="#000000B0",
                max_width_ratio=0.84,
                y_ratio=0.84,
            ),
            motion_pattern=["push_in", "pull_out", "parallax"],
            words_per_caption=6,
            tts_words_per_minute=160,
            tail_ms=800,
            allows_longform=True,
            max_duration_s=None,
            transition="fade",
            voice="af_heart",
        ),
        Template(
            id="landscape-documentary",
            name="Landscape Documentary (16:9)",
            description=(
                "Cinematic 16:9 1920x1080 documentary format with subtle lower-third subtitles, "
                "slow pan/push motion, and relaxed 150 wpm pacing."
            ),
            canvas=LANDSCAPE_CANVAS,
            caption_style=CaptionStyle(
                font_size=44,
                text_color="#F8FAFC",
                stroke_color="#0F172A",
                stroke_width=3,
                box_color="#0F172AA8",
                max_width_ratio=0.82,
                y_ratio=0.86,
            ),
            motion_pattern=["push_in", "pan_right", "pull_out", "pan_left"],
            words_per_caption=6,
            tts_words_per_minute=150,
            tail_ms=1000,
            allows_longform=True,
            max_duration_s=None,
            transition="dissolve",
            voice="am_michael",
        ),
        Template(
            id="landscape-chaptered",
            name="Landscape Chaptered Episode (16:9)",
            description=(
                "Structured 16:9 1920x1080 multi-chapter episode format with content-addressed "
                "chapter caching, YouTube description chapters, and resumable rendering."
            ),
            canvas=LANDSCAPE_CANVAS,
            caption_style=CaptionStyle(
                font_size=46,
                text_color="#FFFFFF",
                stroke_color="#000000",
                stroke_width=4,
                box_color="#090E1AC8",
                max_width_ratio=0.84,
                y_ratio=0.85,
            ),
            motion_pattern=["none", "push_in"],
            words_per_caption=6,
            tts_words_per_minute=155,
            tail_ms=800,
            allows_longform=True,
            max_duration_s=None,
            transition="fade",
            voice="bm_george",
        ),
    )
}

DEFAULT_LONGFORM_TEMPLATE = "landscape-explainer"


def normalize_orientation(value: str) -> Literal["landscape", "vertical"]:
    """Normalize '16:9'/'landscape' or '9:16'/'vertical'/'portrait' into canonical orientation."""
    key = value.strip().lower()
    if key in LONGFORM_ORIENTATIONS:
        return "landscape"
    if key in SHORT_ORIENTATIONS:
        return "vertical"
    raise LongformValidationError(f"unsupported orientation {value!r}; choose '16:9' (landscape) or '9:16' (vertical)")


def plan_allows_longform(plan: Plan) -> bool:
    """Whether `plan` permits multi-minute long-form 16:9 jobs.

    Derived strictly from `plan.max_video_seconds` (configured via `quotas.PLANS` /
    `VS_MAX_VIDEO_SECONDS_<PLAN>` per `docs/DECISIONS.md`) rather than hard-coded plan names.
    Plans capped at or below `SHORTS_MAX_S` (180 s) are shorts-only.
    """
    return plan.max_video_seconds > SHORTS_MAX_S


def effective_max_duration_s(template: Template, plan: Plan) -> int:
    """Effective maximum video duration in seconds for `(template, plan)`.

    Always bounded by `plan.max_video_seconds`. If the template declares a tighter
    `max_duration_s`, the minimum applies. Short templates (`allows_longform=False`)
    stay capped at `min(SHORTS_MAX_S, plan.max_video_seconds)` when evaluated for
    orientation/long-form policy unless already tighter.
    """
    cap = plan.max_video_seconds
    if template.max_duration_s is not None:
        cap = min(cap, template.max_duration_s)
    if not template.allows_longform:
        cap = min(cap, SHORTS_MAX_S)
    return max(1, cap)


def plan_longform_policy(plan: Plan, *, usage: Usage | None = None) -> dict[str, Any]:
    """Summarize the tenant plan's long-form capabilities and quota state."""
    allowed = plan_allows_longform(plan)
    orientations = ["9:16", "16:9"] if allowed else ["9:16"]
    used_s = usage.render_seconds_used if usage is not None else 0
    running = usage.jobs_running if usage is not None else 0
    remaining = max(0, plan.monthly_render_seconds - used_s)
    return {
        "plan": plan.name,
        "longform_allowed": allowed,
        "max_video_seconds": plan.max_video_seconds,
        "shorts_max_seconds": SHORTS_MAX_S,
        "monthly_render_seconds": plan.monthly_render_seconds,
        "render_seconds_used": used_s,
        "render_seconds_remaining": remaining,
        "max_concurrent_jobs": plan.max_concurrent_jobs,
        "jobs_running": running,
        "supported_orientations": orientations,
        "decision_ref": DECISION_DOC_REL,
    }


def read_plan_decision_record(repo_root: Path | None = None) -> str | None:
    """Locate the VS-15-003 plan-limit decision line in `docs/DECISIONS.md`, or None if absent."""
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[2]
    doc = root / DECISION_DOC_REL
    if not doc.is_file():
        return None
    for line in doc.read_text(encoding="utf-8").splitlines():
        if DECISION_MARKER in line and "max_video_seconds" in line:
            return line.strip()
    return None


def resolve_any_template(
    tenant_id: str | uuid.UUID,
    template_id: str,
    *,
    settings: Any | None = None,
) -> tuple[Template, Literal["longform_builtin", "builtin", "tenant"]]:
    """Resolve a template from `LONGFORM_TEMPLATES`, `TEMPLATES`, or the tenant's custom templates.

    Raises `LongformNotFoundError` (404) for another tenant's custom template, and
    `LongformValidationError` (422) for an unknown template ID.
    """
    if template_id in LONGFORM_TEMPLATES:
        return LONGFORM_TEMPLATES[template_id], "longform_builtin"
    if template_id in TEMPLATES:
        return TEMPLATES[template_id], "builtin"
    from video_studio.custom_presets import (
        CustomPresetNotFoundError,
        PresetValidationError,
        resolve_template,
    )

    try:
        tpl = resolve_template(tenant_id, template_id, settings=settings)
    except CustomPresetNotFoundError as exc:
        raise LongformNotFoundError("template not found") from exc
    except PresetValidationError as exc:
        raise LongformValidationError(str(exc)) from exc
    return tpl, "tenant"


def list_longform_templates_for_tenant(
    tenant_id: str | uuid.UUID,
    plan: Plan,
    *,
    settings: Any | None = None,
) -> list[dict[str, Any]]:
    """List built-in 16:9 long-form templates plus tenant custom templates declaring 16:9 or long-form."""
    from video_studio.custom_presets import store_for_settings

    allowed = plan_allows_longform(plan)
    rows: list[dict[str, Any]] = []
    for tpl in LONGFORM_TEMPLATES.values():
        rows.append(serialize_longform_template(tpl, origin="longform_builtin", plan=plan, plan_allowed=allowed))

    store = store_for_settings(settings)
    for entry in store.list_template_catalog(str(tenant_id)):
        if entry.origin != "tenant":
            continue
        tpl = entry.template
        if tpl.allows_longform or tpl.is_landscape:
            rows.append(serialize_longform_template(tpl, origin="tenant", plan=plan, plan_allowed=allowed))
    return rows


def serialize_longform_template(
    tpl: Template,
    *,
    origin: str,
    plan: Plan,
    plan_allowed: bool | None = None,
) -> dict[str, Any]:
    allowed = plan_allows_longform(plan) if plan_allowed is None else plan_allowed
    return {
        "id": tpl.id,
        "name": tpl.name,
        "description": tpl.description,
        "origin": origin,
        "canvas": list(tpl.canvas),
        "orientation": tpl.orientation,
        "aspect_ratio": tpl.aspect_ratio,
        "allows_longform": tpl.allows_longform,
        "template_max_duration_s": tpl.max_duration_s,
        "effective_max_duration_s": effective_max_duration_s(tpl, plan),
        "plan_max_video_seconds": plan.max_video_seconds,
        "allowed_on_plan": allowed if (tpl.allows_longform or tpl.is_landscape) else True,
        "voice": tpl.voice,
        "transition": tpl.transition,
        "words_per_caption": tpl.words_per_caption,
        "tts_words_per_minute": tpl.tts_words_per_minute,
        "tail_ms": tpl.tail_ms,
        "decision_ref": DECISION_DOC_REL,
    }


@dataclass(frozen=True)
class LongformValidationOutcome:
    template: Template
    origin: str
    orientation: Literal["landscape", "vertical"]
    aspect_ratio: str
    canvas: tuple[int, int]
    effective_max_duration_s: int
    estimated_duration_s: int


def validate_template_and_plan_for_longform(
    template: Template,
    plan: Plan,
    *,
    origin: str = "longform_builtin",
    requested_orientation: str | None = None,
    requested_duration_s: int | None = None,
    require_longform_template: bool = True,
) -> LongformValidationOutcome:
    """Validate orientation, template declarations, and plan duration limits.

    - Rejects 16:9 / long durations on templates that do not declare them (422).
    - Rejects long-form 16:9 jobs on plans whose `max_video_seconds` does not allow long-form (403).
    - Rejects requested durations exceeding `min(template.max_duration_s, plan.max_video_seconds)` (422).
    """
    tpl_orientation = template.orientation
    if requested_orientation is not None:
        want = normalize_orientation(requested_orientation)
        if want != tpl_orientation:
            raise LongformValidationError(
                f"template {template.id!r} declares {template.aspect_ratio} ({tpl_orientation}) canvas "
                f"{template.canvas[0]}x{template.canvas[1]}, not {requested_orientation!r}"
            )
    else:
        want = "landscape" if tpl_orientation == "landscape" else "vertical"

    if require_longform_template:
        if not template.is_landscape:
            raise LongformValidationError(
                f"template {template.id!r} is {template.aspect_ratio} ({template.canvas[0]}x{template.canvas[1]}); "
                "long-form 16:9 jobs require a template that declares a 16:9 landscape canvas"
            )
        if not template.allows_longform:
            raise LongformValidationError(
                f"template {template.id!r} does not declare allows_longform=true; "
                "use a long-form 16:9 template or create a custom template with allows_longform=true"
            )

    if (template.allows_longform or template.is_landscape) and not plan_allows_longform(plan):
        raise LongformPlanRestrictionError(
            f"plan '{plan.name}' allows up to {plan.max_video_seconds}s (shorts only per {DECISION_DOC_REL}); "
            "long-form 16:9 jobs require a plan whose max_video_seconds exceeds "
            f"{SHORTS_MAX_S}s"
        )

    eff_max = effective_max_duration_s(template, plan)
    if requested_duration_s is not None:
        if requested_duration_s <= 0:
            raise LongformValidationError("target_duration_s must be positive")
        if requested_duration_s > plan.max_video_seconds:
            raise LongformValidationError(
                f"requested duration ({requested_duration_s}s) exceeds plan '{plan.name}' "
                f"max_video_seconds limit of {plan.max_video_seconds}s (per {DECISION_DOC_REL})"
            )
        if template.max_duration_s is not None and requested_duration_s > template.max_duration_s:
            raise LongformValidationError(
                f"requested duration ({requested_duration_s}s) exceeds template {template.id!r} "
                f"max_duration_s limit of {template.max_duration_s}s"
            )
        if not template.allows_longform and requested_duration_s > SHORTS_MAX_S:
            raise LongformValidationError(
                f"requested duration ({requested_duration_s}s) exceeds the {SHORTS_MAX_S}s short-form limit "
                f"for template {template.id!r} (allows_longform=false)"
            )
        est_s = requested_duration_s
    else:
        est_s = min(eff_max, max(180, SHORTS_MAX_S)) if template.allows_longform else min(eff_max, 60)

    return LongformValidationOutcome(
        template=template,
        origin=origin,
        orientation=want,
        aspect_ratio=aspect_ratio_label(*template.canvas),
        canvas=template.canvas,
        effective_max_duration_s=eff_max,
        estimated_duration_s=est_s,
    )


def validate_timeline_for_template_and_plan(
    tl: Timeline,
    template: Template,
    plan: Plan,
) -> None:
    """Verify a `Timeline` conforms to both its declaring `Template` and tenant `Plan`.

    - Portrait 9:16 templates refuse 16:9 timelines and durations > `min(SHORTS_MAX_S, plan.max_video_seconds)`.
    - Templates declaring 16:9 (`canvas=(1920, 1080)`) and `allows_longform=True` accept 16:9 timelines
      up to `min(template.max_duration_s or plan.max_video_seconds, plan.max_video_seconds)`.
    - Plans whose `max_video_seconds <= SHORTS_MAX_S` refuse long-form timelines.
    """
    if (tl.width, tl.height) != template.canvas:
        raise LongformValidationError(
            f"timeline canvas {tl.width}x{tl.height} ({canvas_orientation(tl.width, tl.height)}) does not match "
            f"template {template.id!r} canvas {template.canvas[0]}x{template.canvas[1]} ({template.orientation})"
        )
    if (tl.is_landscape or tl.duration_ms > SHORTS_MAX_S * 1000) and not template.allows_longform:
        if tl.duration_ms > SHORTS_MAX_S * 1000:
            raise LongformValidationError(
                f"timeline duration {tl.duration_ms / 1000:.1f}s exceeds short-form limit ({SHORTS_MAX_S}s) "
                f"for template {template.id!r} (allows_longform=false)"
            )
        if tl.is_landscape and template.canvas == VERTICAL_CANVAS:
            raise LongformValidationError(f"template {template.id!r} does not declare 16:9 landscape support")
    if (template.allows_longform or tl.is_landscape) and not plan_allows_longform(plan):
        raise LongformPlanRestrictionError(
            f"plan '{plan.name}' allows up to {plan.max_video_seconds}s (shorts only per {DECISION_DOC_REL})"
        )
    max_ms = effective_max_duration_s(template, plan) * 1000
    if tl.duration_ms > max_ms:
        raise LongformValidationError(
            f"timeline duration {tl.duration_ms / 1000:.1f}s exceeds effective limit of "
            f"{max_ms // 1000}s for template {template.id!r} on plan '{plan.name}'"
        )


def check_longform_quota(
    plan: Plan,
    usage: Usage,
    now,
    *,
    requested_s: int,
    anchor_day: int | None = None,
) -> dict[str, Any]:
    """Evaluate quota admission for a long-form job using `quotas.check_admission`."""
    decision = check_admission(plan, usage, now, anchor_day=anchor_day, requested_ms=requested_s * 1000)
    return {
        "allowed": decision.allowed,
        "reason": decision.reason,
        "retry_after_s": decision.retry_after_s,
        "plan": plan.name,
        "max_video_seconds": plan.max_video_seconds,
        "monthly_render_seconds": plan.monthly_render_seconds,
        "render_seconds_used": usage.render_seconds_used,
        "render_seconds_remaining": max(0, plan.monthly_render_seconds - usage.render_seconds_used),
        "max_concurrent_jobs": plan.max_concurrent_jobs,
        "jobs_running": usage.jobs_running,
    }


__all__ = [
    "DECISION_DOC_REL",
    "DECISION_MARKER",
    "DEFAULT_LONGFORM_TEMPLATE",
    "LONGFORM_ORIENTATIONS",
    "LONGFORM_TEMPLATES",
    "SHORT_ORIENTATIONS",
    "LongformError",
    "LongformNotFoundError",
    "LongformPlanRestrictionError",
    "LongformValidationError",
    "LongformValidationOutcome",
    "check_longform_quota",
    "effective_max_duration_s",
    "list_longform_templates_for_tenant",
    "normalize_orientation",
    "plan_allows_longform",
    "plan_longform_policy",
    "read_plan_decision_record",
    "resolve_any_template",
    "serialize_longform_template",
    "validate_template_and_plan_for_longform",
    "validate_timeline_for_template_and_plan",
]
