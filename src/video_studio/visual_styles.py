"""Per-job visual style presets and fal.ai model quality tiers (VS-08-012).

Visual styles map a style slug (built-in such as ``anime``, ``watercolor``, ``claymation``, ``cinematic``
or a tenant-owned custom style preset stored in ``visual_style_presets``) into fal.ai image and video
prompts plus negative prompts.

Quality tiers (``standard``, ``high``, ``ultra``) map to configurable fal.ai image/video models, optional
configured unit prices, optional per-tier caps (always bounded by ``VS_FAL_MAX_USD_PER_JOB``), and optional
per-plan tier allowlists configured in ``Settings`` (never hard-coded fixed ceilings or prices).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import VisualStylePreset

QualityTier = Literal["standard", "high", "ultra"]
QUALITY_TIERS: tuple[QualityTier, ...] = ("standard", "high", "ultra")
DEFAULT_QUALITY_TIER: QualityTier = "standard"

STYLE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

BASE_IMAGE_PROMPT = "{query}, vertical 9:16 photograph, natural light, high detail, no text, no watermark"
BASE_VIDEO_PROMPT = (
    "{query}, vertical 9:16 video, smooth camera motion, natural light, high detail, no text, no watermark"
)
BASE_VIDEO_NEGATIVE_PROMPT = "text, watermark, low quality, distorted"

MODEL_LICENSES: dict[str, str] = {
    "fal-ai/flux/schnell": "AI-generated; FLUX.1 [schnell] Apache-2.0",
    "fal-ai/flux/dev": "AI-generated; FLUX.1 [dev] (fal.ai)",
    "fal-ai/flux-pro/v1.1": "AI-generated; FLUX 1.1 [pro] (fal.ai)",
    "fal-ai/ltx-video": "AI-generated; LTX-Video (OpenRAIL-M)",
    "fal-ai/ltx-video-13b-distilled": "AI-generated; LTX-Video 13B Distilled (OpenRAIL-M)",
    "fal-ai/kling-video/v1.6/standard/text-to-video": "AI-generated; Kling Video v1.6 (fal.ai)",
}

_TIER_DESCRIPTIONS: dict[QualityTier, tuple[str, str]] = {
    "standard": ("Standard", "Fast, economical fal.ai models suited to everyday short-form production."),
    "high": ("High", "Higher-detail fal.ai image and motion models with stronger visual fidelity."),
    "ultra": ("Ultra", "Flagship fal.ai pro-grade image and video models for hero visuals."),
}


class VisualStyleNotFoundError(LookupError):
    """A referenced custom visual style preset does not exist or belongs to another tenant (404)."""


class UnknownVisualStyleError(ValueError):
    """A visual style slug is neither a built-in style nor a custom style of this tenant (422)."""


class TierNotAllowedError(PermissionError):
    """The tenant's plan does not allow the requested quality tier under current server configuration (403)."""


@dataclass(frozen=True)
class VisualStyleSpec:
    """Resolved visual style applied to fal.ai image and video prompt construction."""

    id: str
    name: str
    description: str
    prompt_suffix: str
    negative_prompt: str | None = None
    origin: Literal["builtin", "tenant"] = "builtin"
    default_quality_tier: QualityTier | None = None
    preset_id: str | None = None

    def to_snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "prompt_suffix": self.prompt_suffix,
            "origin": self.origin,
        }
        if self.negative_prompt:
            out["negative_prompt"] = self.negative_prompt
        if self.default_quality_tier is not None:
            out["default_quality_tier"] = self.default_quality_tier
        if self.preset_id is not None:
            out["preset_id"] = self.preset_id
        return out

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> VisualStyleSpec:
        tier = data.get("default_quality_tier")
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            description=str(data.get("description") or ""),
            prompt_suffix=str(data["prompt_suffix"]),
            negative_prompt=str(data["negative_prompt"]) if data.get("negative_prompt") else None,
            origin="tenant" if data.get("origin") == "tenant" else "builtin",
            default_quality_tier=tier if tier in QUALITY_TIERS else None,
            preset_id=str(data["preset_id"]) if data.get("preset_id") else None,
        )


@dataclass(frozen=True)
class QualityTierSpec:
    """Resolved fal.ai model mapping, pricing, cap, and plan eligibility for one quality tier."""

    id: QualityTier
    name: str
    description: str
    image_model: str
    video_model: str
    image_price_per_megapixel_usd: float | None
    video_price_usd: float | None
    max_usd_per_job: float
    allowed_on_plan: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "image_model": self.image_model,
            "video_model": self.video_model,
            "image_price_per_megapixel_usd": self.image_price_per_megapixel_usd,
            "video_price_usd": self.video_price_usd,
            "max_usd_per_job": self.max_usd_per_job,
            "allowed_on_plan": self.allowed_on_plan,
        }


BUILTIN_VISUAL_STYLES: dict[str, VisualStyleSpec] = {
    s.id: s
    for s in (
        VisualStyleSpec(
            id="photorealistic",
            name="Photorealistic",
            description="Natural candid photography with realistic light, crisp focus, and authentic textures.",
            prompt_suffix="photorealistic natural light photography, crisp lens detail, authentic color",
            negative_prompt="cartoon, anime, painting, plastic skin, CGI artifacts",
        ),
        VisualStyleSpec(
            id="anime",
            name="Anime",
            description="Vibrant Japanese anime illustration with clean linework, cel shading, and luminous light.",
            prompt_suffix=(
                "anime key visual illustration, crisp ink linework, vibrant cel shading, expressive cinematic lighting"
            ),
            negative_prompt="photorealistic, live action, blurry, 3d render",
        ),
        VisualStyleSpec(
            id="watercolor",
            name="Watercolor",
            description="Hand-painted watercolor washes with delicate pigment bleeds on cold-press textured paper.",
            prompt_suffix=(
                "hand-painted watercolor illustration on cold-press cotton paper, translucent washes, soft brushwork"
            ),
            negative_prompt="photorealistic, harsh neon, plastic 3d, digital noise",
        ),
        VisualStyleSpec(
            id="claymation",
            name="Claymation",
            description="Tactile stop-motion clay diorama with sculpted matte surfaces and warm studio rim light.",
            prompt_suffix=(
                "stop-motion claymation diorama, hand-sculpted matte modeling clay, "
                "subtle fingerprint texture, warm miniature studio lighting"
            ),
            negative_prompt="flat 2d, anime, photorealistic human skin, glitch",
        ),
        VisualStyleSpec(
            id="cinematic",
            name="Cinematic",
            description="Anamorphic 35mm cinema still with dramatic lighting, shallow depth of field, and film grain.",
            prompt_suffix=(
                "cinematic 35mm anamorphic film frame, dramatic chiaroscuro lighting, "
                "shallow depth of field, subtle film grain, rich color grade"
            ),
            negative_prompt="flat lighting, amateur snapshot, oversaturated cartoon",
        ),
        VisualStyleSpec(
            id="comic",
            name="Comic",
            description=(
                "Bold graphic-novel ink illustration with expressive hatching, halftone accents, and punchy contrast."
            ),
            prompt_suffix=(
                "graphic novel comic book illustration, bold ink outlines, dynamic shading, vivid print colors"
            ),
            negative_prompt="photorealistic, blurry, muted wash",
        ),
        VisualStyleSpec(
            id="3d-render",
            name="3D Render",
            description="Stylized high-craft 3D CGI with soft subsurface scattering and volumetric studio lighting.",
            prompt_suffix=(
                "stylized 3D CGI render, soft subsurface scattering, volumetric studio lighting, tactile materials"
            ),
            negative_prompt="flat 2d sketch, hand-drawn ink, grainy VHS",
        ),
        VisualStyleSpec(
            id="oil-painting",
            name="Oil Painting",
            description="Classical oil painting on canvas with expressive impasto brushwork and warm gallery light.",
            prompt_suffix=(
                "classical oil painting on woven canvas, rich impasto brushwork, warm directional gallery lighting"
            ),
            negative_prompt="digital vector, anime, modern smartphone snapshot",
        ),
        VisualStyleSpec(
            id="minimalist",
            name="Minimalist",
            description="Clean editorial illustration with balanced negative space, refined shapes, and calm palettes.",
            prompt_suffix=(
                "modern minimalist editorial illustration, balanced negative space, "
                "crisp geometric forms, refined muted palette"
            ),
            negative_prompt="cluttered background, noisy texture, busy details",
        ),
        VisualStyleSpec(
            id="retro-pixel",
            name="Retro Pixel",
            description="Nostalgic crisp pixel art with curated arcade color palettes and clean pixel clusters.",
            prompt_suffix="crisp retro 16-bit pixel art scene, curated vibrant arcade palette, clean pixel clusters",
            negative_prompt="blurry upscaling, photorealistic, smooth airbrush",
        ),
    )
}


LEGACY_VISUAL_STYLE_ALIASES: dict[str, str] = {
    "oil_painting": "oil-painting",
    "cinematic_realism": "cinematic",
    "cinematic-realism": "cinematic",
    "anime_illustration": "anime",
    "anime-illustration": "anime",
    "dark_noir": "cinematic",
    "dark-noir": "cinematic",
    "retro_vintage": "cinematic",
    "retro-vintage": "cinematic",
    "corporate_clean": "minimalist",
    "corporate-clean": "minimalist",
    "sci_fi_futuristic": "3d-render",
    "sci-fi-futuristic": "3d-render",
    "nature_documentary": "photorealistic",
    "nature-documentary": "photorealistic",
    "coin_financials": "oil-painting",
    "coin-financials": "oil-painting",
}


def normalize_style_slug(raw: str) -> str:
    cleaned = raw.strip().lower()
    return LEGACY_VISUAL_STYLE_ALIASES.get(cleaned, cleaned)


def validate_quality_tier(tier: str | None) -> QualityTier | None:
    if tier is None:
        return None
    normalized = tier.strip().lower()
    if normalized not in QUALITY_TIERS:
        raise ValueError(f"unknown quality tier {tier!r}; choose one of {', '.join(QUALITY_TIERS)}")
    return normalized  # type: ignore[return-value]


def _parse_plan_tiers(raw: str | None) -> frozenset[QualityTier] | None:
    """Parse an operator-configured comma-separated tier allowlist; None means all tiers allowed."""
    if raw is None or not raw.strip():
        return None
    parsed: list[QualityTier] = []
    for token in raw.split(","):
        cleaned = token.strip().lower()
        if not cleaned:
            continue
        if cleaned in QUALITY_TIERS:
            parsed.append(cleaned)  # type: ignore[arg-type]
    return frozenset(parsed)


def allowed_tiers_for_plan(settings: Settings, plan_name: str | None) -> frozenset[QualityTier]:
    """Return the quality tiers allowed for `plan_name` under current server settings."""
    if not plan_name:
        return frozenset(QUALITY_TIERS)
    raw_by_plan = {
        "free": settings.fal_plan_tiers_free,
        "pro": settings.fal_plan_tiers_pro,
        "business": settings.fal_plan_tiers_business,
    }
    configured = _parse_plan_tiers(raw_by_plan.get(plan_name))
    return frozenset(QUALITY_TIERS) if configured is None else configured


def check_plan_allows_tier(settings: Settings, plan_name: str | None, tier: QualityTier) -> None:
    """Raise ``TierNotAllowedError`` when the operator restricted `plan_name` from using `tier`."""
    allowed = allowed_tiers_for_plan(settings, plan_name)
    if tier not in allowed:
        allowed_list = ", ".join(t for t in QUALITY_TIERS if t in allowed) or "none"
        raise TierNotAllowedError(
            f"quality tier {tier!r} is not enabled for the {plan_name!r} plan (allowed: {allowed_list})"
        )


def resolve_quality_tier(
    settings: Settings,
    tier: str | None = None,
    *,
    plan_name: str | None = None,
) -> QualityTierSpec:
    """Resolve fal.ai models, configured prices, per-job cap, and plan eligibility for `tier`."""
    resolved: QualityTier = validate_quality_tier(tier) or DEFAULT_QUALITY_TIER
    base_cap = float(settings.fal_max_usd_per_job)
    if resolved == "standard":
        image_model = settings.fal_image_model
        video_model = settings.fal_video_model
        image_price: float | None = float(settings.fal_image_price_per_megapixel_usd)
        video_price: float | None = float(settings.fal_video_price_usd)
        tier_cap = base_cap
    elif resolved == "high":
        image_model = settings.fal_high_image_model
        video_model = settings.fal_high_video_model
        image_price = (
            float(settings.fal_high_image_price_per_megapixel_usd)
            if settings.fal_high_image_price_per_megapixel_usd is not None
            else None
        )
        video_price = (
            float(settings.fal_high_video_price_usd) if settings.fal_high_video_price_usd is not None else None
        )
        tier_cap = (
            min(float(settings.fal_high_max_usd_per_job), base_cap)
            if settings.fal_high_max_usd_per_job is not None
            else base_cap
        )
    else:
        image_model = settings.fal_ultra_image_model
        video_model = settings.fal_ultra_video_model
        image_price = (
            float(settings.fal_ultra_image_price_per_megapixel_usd)
            if settings.fal_ultra_image_price_per_megapixel_usd is not None
            else None
        )
        video_price = (
            float(settings.fal_ultra_video_price_usd) if settings.fal_ultra_video_price_usd is not None else None
        )
        tier_cap = (
            min(float(settings.fal_ultra_max_usd_per_job), base_cap)
            if settings.fal_ultra_max_usd_per_job is not None
            else base_cap
        )

    label, desc = _TIER_DESCRIPTIONS[resolved]
    allowed = resolved in allowed_tiers_for_plan(settings, plan_name)
    return QualityTierSpec(
        id=resolved,
        name=label,
        description=desc,
        image_model=image_model,
        video_model=video_model,
        image_price_per_megapixel_usd=image_price,
        video_price_usd=video_price,
        max_usd_per_job=round(tier_cap, 6),
        allowed_on_plan=allowed,
    )


def effective_fal_prices(settings: Settings, tier_spec: QualityTierSpec) -> tuple[float, float]:
    """Return `(price_per_megapixel, price_per_video)` used for fal `CostBudget` reservations.

    Uses configured tier prices first, then canonical ``MODEL_PRICING`` entries if present, and
    finally falls back to the server's configured standard fal prices so ``CostBudget`` always
    enforces the per-job fal cap rather than allowing unpriced bypasses.
    """
    from video_studio.providers.budget import MODEL_PRICING

    img_price = tier_spec.image_price_per_megapixel_usd
    if img_price is None:
        entry = MODEL_PRICING.get(f"fal:{tier_spec.image_model}")
        if isinstance(entry, dict) and isinstance(entry.get("unit_price_usd"), int | float):
            img_price = float(entry["unit_price_usd"])
        else:
            img_price = float(settings.fal_image_price_per_megapixel_usd)

    vid_price = tier_spec.video_price_usd
    if vid_price is None:
        entry = MODEL_PRICING.get(f"fal:{tier_spec.video_model}")
        if isinstance(entry, dict) and isinstance(entry.get("unit_price_usd"), int | float):
            vid_price = float(entry["unit_price_usd"])
        else:
            vid_price = float(settings.fal_video_price_usd)

    return img_price, vid_price


def model_license(model: str, kind: Literal["image", "video"]) -> str:
    """Return license metadata for a fal.ai model id."""
    if model in MODEL_LICENSES:
        return MODEL_LICENSES[model]
    return f"AI-generated; fal.ai ({model})"


def build_fal_image_prompt(query: str, style: VisualStyleSpec | None) -> str:
    """Map a scene query and optional visual style into a fal.ai image prompt."""
    if style is None:
        return BASE_IMAGE_PROMPT.format(query=query)
    return f"{query}, {style.prompt_suffix}, vertical 9:16, high detail, no text, no watermark"


def build_fal_video_prompt(query: str, style: VisualStyleSpec | None) -> str:
    """Map a scene query and optional visual style into a fal.ai video prompt."""
    if style is None:
        return BASE_VIDEO_PROMPT.format(query=query)
    return (
        f"{query}, {style.prompt_suffix}, vertical 9:16 video, smooth camera motion, high detail, no text, no watermark"
    )


def build_fal_negative_prompt(style: VisualStyleSpec | None, base: str = BASE_VIDEO_NEGATIVE_PROMPT) -> str:
    """Combine base negative tokens with any style-specific negative prompt tokens."""
    if style is None or not style.negative_prompt:
        return base
    return f"{base}, {style.negative_prompt}"


def spec_from_row(row: VisualStylePreset) -> VisualStyleSpec:
    tier = row.default_quality_tier if row.default_quality_tier in QUALITY_TIERS else None
    return VisualStyleSpec(
        id=row.slug,
        name=row.name,
        description=row.description or "",
        prompt_suffix=row.prompt_suffix,
        negative_prompt=row.negative_prompt,
        origin="tenant",
        default_quality_tier=tier,  # type: ignore[arg-type]
        preset_id=str(row.id),
    )


def owned_visual_style(
    db: Session,
    tenant_id: uuid.UUID,
    style_ref: str,
) -> VisualStylePreset | None:
    """Look up a tenant-owned custom visual style by UUID or slug. Never returns another tenant's row."""
    cleaned = style_ref.strip()
    try:
        uid = uuid.UUID(cleaned)
    except ValueError:
        uid = None
    if uid is not None:
        return db.execute(
            select(VisualStylePreset).where(VisualStylePreset.id == uid, VisualStylePreset.tenant_id == tenant_id)
        ).scalar_one_or_none()
    return db.execute(
        select(VisualStylePreset).where(
            VisualStylePreset.slug == normalize_style_slug(cleaned),
            VisualStylePreset.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()


def resolve_visual_style(
    db: Session | None,
    tenant_id: uuid.UUID | None,
    style_ref: str | None,
) -> VisualStyleSpec | None:
    """Resolve a built-in style slug or a tenant-owned custom visual style (by UUID or slug).

    - Built-in slug -> returns the built-in ``VisualStyleSpec``.
    - UUID -> looks up owned ``VisualStylePreset``; missing or cross-tenant raises ``VisualStyleNotFoundError`` (404).
    - Non-UUID slug -> checks tenant's custom styles; if absent raises ``UnknownVisualStyleError`` (422) so
      another tenant's private style slugs are never disclosed.
    """
    if style_ref is None:
        return None
    cleaned = style_ref.strip()
    if not cleaned:
        raise UnknownVisualStyleError("visual_style cannot be blank")

    normalized = normalize_style_slug(cleaned)
    if normalized in BUILTIN_VISUAL_STYLES:
        return BUILTIN_VISUAL_STYLES[normalized]

    is_uuid = False
    try:
        uuid.UUID(cleaned)
        is_uuid = True
    except ValueError:
        is_uuid = False

    if db is not None and tenant_id is not None:
        row = owned_visual_style(db, tenant_id, cleaned)
        if row is not None:
            return spec_from_row(row)

    if is_uuid:
        raise VisualStyleNotFoundError("visual style not found")
    known = ", ".join(BUILTIN_VISUAL_STYLES)
    raise UnknownVisualStyleError(
        f"unknown visual style {style_ref!r}; choose a built-in style ({known}) or a custom style"
    )


def resolve_visual_style_from_options(options: dict[str, Any] | None) -> VisualStyleSpec | None:
    """Reconstruct a ``VisualStyleSpec`` from a job's persisted options (snapshot first, else built-in slug)."""
    if not options:
        return None
    snap = options.get("_visual_style_snapshot")
    if isinstance(snap, dict) and snap.get("id") and snap.get("prompt_suffix"):
        return VisualStyleSpec.from_snapshot(snap)
    slug = options.get("visual_style")
    if isinstance(slug, str):
        return BUILTIN_VISUAL_STYLES.get(normalize_style_slug(slug))
    return None


def list_visual_styles_catalog(
    db: Session,
    tenant_id: uuid.UUID,
    settings: Settings,
    *,
    plan_name: str | None = None,
    origin: Literal["builtin", "tenant"] | None = None,
) -> dict[str, Any]:
    """Build the `GET /v1/visual-styles` response for the authenticated tenant."""
    styles: list[dict[str, Any]] = []
    if origin in (None, "builtin"):
        for spec in BUILTIN_VISUAL_STYLES.values():
            styles.append(
                {
                    "id": None,
                    "slug": spec.id,
                    "name": spec.name,
                    "description": spec.description,
                    "prompt_suffix": spec.prompt_suffix,
                    "negative_prompt": spec.negative_prompt,
                    "default_quality_tier": spec.default_quality_tier,
                    "origin": "builtin",
                    "created_at": None,
                    "updated_at": None,
                }
            )
    if origin in (None, "tenant"):
        rows = list(
            db.execute(
                select(VisualStylePreset)
                .where(VisualStylePreset.tenant_id == tenant_id)
                .order_by(VisualStylePreset.created_at.desc())
            ).scalars()
        )
        for row in rows:
            styles.append(
                {
                    "id": str(row.id),
                    "slug": row.slug,
                    "name": row.name,
                    "description": row.description,
                    "prompt_suffix": row.prompt_suffix,
                    "negative_prompt": row.negative_prompt,
                    "default_quality_tier": row.default_quality_tier,
                    "origin": "tenant",
                    "created_at": row.created_at.isoformat(),
                    "updated_at": row.updated_at.isoformat(),
                }
            )
    tiers = [resolve_quality_tier(settings, t, plan_name=plan_name).to_dict() for t in QUALITY_TIERS]
    return {
        "default_quality_tier": DEFAULT_QUALITY_TIER,
        "fal_max_usd_per_job": float(settings.fal_max_usd_per_job),
        "styles": styles,
        "tiers": tiers,
    }
