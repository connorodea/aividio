"""Fair-use guardrail classification, tenant policy management, audit logging, and safety validation.

Enforces transformative-commentary defaults on unlicensed sourced clips while allowing normal use
(with attribution) on Creative Commons, public-domain, and licensed stock clips. Rejects
storyboards and RenderSpec payloads that violate tenant limits, takedowns, blocked sources, or
real-person likeness consent rules with RFC 6901 JSON pointers naming the exact rule and setting.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.clip_sourcing_models import (
    ClipBlockedSource,
    ClipSourcingPolicy,
    ClipSourcingPolicyAudit,
    SourcedClip,
)
from video_studio.db import utcnow
from video_studio.dubbing import ConsentAttestation
from video_studio.render_spec import (
    AudioClipSpec,
    CaptionClipSpec,
    ImageClipSpec,
    MotionClipSpec,
    RenderSpec,
    TextClipSpec,
    ValidationIssue,
    VideoClipSpec,
    json_pointer,
)

UseMode = Literal["licensed", "fair_use_excerpt"]
LicenseKind = Literal["cc-by", "cc-by-sa", "cc0", "public_domain", "licensed_stock", "standard", "unknown"]

LICENSED_LICENSES: frozenset[str] = frozenset({"cc-by", "cc-by-sa", "cc0", "public_domain", "licensed_stock"})
ATTRIBUTION_REQUIRED_LICENSES: frozenset[str] = frozenset({"cc-by", "cc-by-sa"})

FORBIDDEN_LIKENESS_OPS: frozenset[str] = frozenset(
    {
        "deepfake",
        "face_swap",
        "faceswap",
        "voice_clone",
        "voice_match",
        "voice_convert",
        "lip_sync_override",
        "synthetic_likeness",
        "talking_photo",
    }
)

# Default fair-use guardrail values (transformative commentary defaults).
DEFAULT_MAX_EXCERPT_SECONDS: float = 10.0
DEFAULT_MAX_UNLICENSED_RATIO: float = 0.30
DEFAULT_MAX_SOURCE_COVERAGE_RATIO: float = 0.50


class GuardrailPolicy(BaseModel):
    """Tenant-configurable clip-sourcing fair-use guardrails."""

    model_config = ConfigDict(extra="forbid")

    max_excerpt_seconds: float = Field(default=DEFAULT_MAX_EXCERPT_SECONDS, ge=1.0, le=120.0)
    max_unlicensed_ratio: float = Field(default=DEFAULT_MAX_UNLICENSED_RATIO, ge=0.0, le=1.0)
    max_source_coverage_ratio: float = Field(default=DEFAULT_MAX_SOURCE_COVERAGE_RATIO, ge=0.05, le=0.95)
    require_commentary_overlay: bool = True
    require_attribution_overlay: bool = True
    block_full_length_reposts: bool = True
    block_music_only: bool = True
    allow_web_video_fallback: bool = True
    human_approval_required: bool = True

    def as_audit_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class GuardrailPolicyPatch(BaseModel):
    """Partial update payload for `PUT /v1/clips/policy`."""

    model_config = ConfigDict(extra="forbid")

    max_excerpt_seconds: float | None = Field(default=None, ge=1.0, le=120.0)
    max_unlicensed_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    max_source_coverage_ratio: float | None = Field(default=None, ge=0.05, le=0.95)
    require_commentary_overlay: bool | None = None
    require_attribution_overlay: bool | None = None
    block_full_length_reposts: bool | None = None
    block_music_only: bool | None = None
    allow_web_video_fallback: bool | None = None
    human_approval_required: bool | None = None
    reason: str = Field(default="", max_length=1000)


class GuardrailIssue(BaseModel):
    """Structured guardrail violation with RFC 6901 JSON pointer, rule name, and policy setting."""

    pointer: str
    code: str
    rule: str
    setting: str
    message: str

    def to_validation_issue(self) -> ValidationIssue:
        return ValidationIssue(
            pointer=self.pointer,
            code=self.code,
            message=f"{self.message} [rule={self.rule}; setting={self.setting}]",
        )


class GuardrailValidationResult(BaseModel):
    """Outcome of validating a storyboard draft or render spec against clip-sourcing guardrails."""

    valid: bool
    errors: list[GuardrailIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SourcedClipInfo:
    """Lightweight view of a sourced clip used by guardrail validators (DB-free testable)."""

    clip_id: str
    source_url: str
    domain: str
    platform: str
    channel_owner: str
    title: str
    license_detected: str
    use_mode: UseMode
    attribution_text: str
    duration_ms: int
    source_duration_ms: int | None = None
    is_music_only: bool = False
    has_real_person: bool = False
    taken_down: bool = False
    media_id: str | None = None
    upload_id: str | None = None
    sha256: str | None = None

    @classmethod
    def from_row(cls, row: SourcedClip) -> SourcedClipInfo:
        mode: UseMode = "licensed" if row.use_mode == "licensed" else "fair_use_excerpt"
        return cls(
            clip_id=str(row.id),
            source_url=row.source_url,
            domain=row.domain,
            platform=row.platform,
            channel_owner=row.channel_owner,
            title=row.title,
            license_detected=row.license_detected,
            use_mode=mode,
            attribution_text=row.attribution_text,
            duration_ms=int(row.duration_ms),
            source_duration_ms=int(row.source_duration_ms) if row.source_duration_ms is not None else None,
            is_music_only=bool(row.is_music_only),
            has_real_person=bool(row.has_real_person),
            taken_down=bool(row.taken_down),
            media_id=str(row.media_id),
            upload_id=str(row.upload_id) if row.upload_id is not None else None,
            sha256=row.sha256,
        )


@dataclass(frozen=True, slots=True)
class BlockedSourceRule:
    """One tenant blocked-source matcher (`url`, `domain`, or `channel`)."""

    block_id: str
    match_kind: str
    value: str
    reason: str = ""

    @classmethod
    def from_row(cls, row: ClipBlockedSource) -> BlockedSourceRule:
        return cls(
            block_id=str(row.id),
            match_kind=row.match_kind,
            value=row.value,
            reason=row.reason or "",
        )


def normalize_license(raw: str | None) -> LicenseKind:
    """Normalize heterogeneous platform license labels into canonical license tokens."""
    if not raw or not raw.strip():
        return "unknown"
    text = raw.strip().lower().replace("_", "-")
    if "cc0" in text or "cc-zero" in text or "zero" in text and "creative" in text:
        return "cc0"
    if "public domain" in text or "public-domain" in text or text in {"pd", "usgov", "nasa", "gov"}:
        return "public_domain"
    if "cc-by-sa" in text or "cc by-sa" in text or "sharealike" in text:
        return "cc-by-sa"
    if "cc-by" in text or "cc by" in text or "creativecommons" in text or "creativecommon" in text:
        return "cc-by"
    if "licensed-stock" in text or "pexels" in text or "pixabay" in text or "cleared-commercial" in text:
        return "licensed_stock"
    if text in {"youtube", "standard", "standard-youtube-license", "all-rights-reserved", "copyrighted"}:
        return "standard"
    return "unknown"


def classify_use_mode(license_detected: str | None) -> UseMode:
    """Classify a clip as `licensed` (CC/PD/licensed library) or `fair_use_excerpt` (unlicensed)."""
    norm = normalize_license(license_detected)
    return "licensed" if norm in LICENSED_LICENSES else "fair_use_excerpt"


def extract_domain(url: str) -> str:
    """Return normalized lowercase hostname from a URL (empty string on parse failure)."""
    try:
        host = urlsplit(url.strip()).hostname or ""
    except ValueError:
        return ""
    return host.rstrip(".").lower()


def format_attribution(channel_owner: str, platform: str, license_detected: str) -> str:
    """Build deterministic on-screen attribution text naming channel/owner and platform."""
    owner = (channel_owner or "Unknown Creator").strip()[:120]
    plat = (platform or "Web").strip().replace("_", " ").title()[:40]
    norm = normalize_license(license_detected)
    if norm == "public_domain":
        return f"Source: {owner} / {plat} (Public Domain)"[:300]
    if norm in ("cc-by", "cc-by-sa", "cc0"):
        return f"Source: {owner} / {plat} ({norm.upper()})"[:300]
    if norm == "licensed_stock":
        return f"Source: {owner} / {plat} (Licensed)"[:300]
    return f"Source: {owner} / {plat}"[:300]


def policy_from_row(row: ClipSourcingPolicy | None) -> GuardrailPolicy:
    if row is None:
        return GuardrailPolicy()
    return GuardrailPolicy(
        max_excerpt_seconds=float(row.max_excerpt_seconds),
        max_unlicensed_ratio=float(row.max_unlicensed_ratio),
        max_source_coverage_ratio=float(row.max_source_coverage_ratio),
        require_commentary_overlay=bool(row.require_commentary_overlay),
        require_attribution_overlay=bool(row.require_attribution_overlay),
        block_full_length_reposts=bool(row.block_full_length_reposts),
        block_music_only=bool(row.block_music_only),
        allow_web_video_fallback=bool(row.allow_web_video_fallback),
        human_approval_required=bool(row.human_approval_required),
    )


def get_tenant_policy(db: Session, tenant_id: uuid.UUID) -> GuardrailPolicy:
    """Return the tenant's configured guardrail policy, or safe transformative defaults."""
    row = db.scalar(select(ClipSourcingPolicy).where(ClipSourcingPolicy.tenant_id == tenant_id))
    return policy_from_row(row)


def update_tenant_policy(
    db: Session,
    tenant_id: uuid.UUID,
    patch: GuardrailPolicyPatch,
    *,
    changed_by: str,
) -> tuple[GuardrailPolicy, ClipSourcingPolicyAudit]:
    """Update a tenant's guardrail settings and append an immutable audit-trail record."""
    row = db.scalar(select(ClipSourcingPolicy).where(ClipSourcingPolicy.tenant_id == tenant_id))
    before = policy_from_row(row)
    updates = patch.model_dump(exclude_none=True, exclude={"reason"})
    merged_data = {**before.model_dump(), **updates}
    after = GuardrailPolicy.model_validate(merged_data)
    now = utcnow()
    if row is None:
        row = ClipSourcingPolicy(
            tenant_id=tenant_id,
            **after.model_dump(),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        for field_name, value in after.model_dump().items():
            setattr(row, field_name, value)
        row.updated_at = now

    audit_row = ClipSourcingPolicyAudit(
        tenant_id=tenant_id,
        changed_by=changed_by[:200],
        reason=(patch.reason or "").strip()[:1000],
        before_json=before.as_audit_dict(),
        after_json=after.as_audit_dict(),
        created_at=now,
    )
    db.add(audit_row)
    db.flush()
    return after, audit_row


def list_policy_audits(db: Session, tenant_id: uuid.UUID, *, limit: int = 50) -> list[ClipSourcingPolicyAudit]:
    stmt = (
        select(ClipSourcingPolicyAudit)
        .where(ClipSourcingPolicyAudit.tenant_id == tenant_id)
        .order_by(ClipSourcingPolicyAudit.created_at.desc())
        .limit(limit)
    )
    return list(db.scalars(stmt))


def match_blocked_source(
    rules: Sequence[BlockedSourceRule],
    *,
    source_url: str | None = None,
    domain: str | None = None,
    channel_owner: str | None = None,
) -> BlockedSourceRule | None:
    """Return the first matching blocked-source rule, or None."""
    norm_url = (source_url or "").strip().rstrip("/").lower()
    norm_domain = (domain or extract_domain(source_url or "")).strip().rstrip(".").lower()
    norm_channel = (channel_owner or "").strip().lower()
    for rule in rules:
        kind = rule.match_kind.strip().lower()
        val = rule.value.strip().lower()
        if not val:
            continue
        if kind == "url" and norm_url and norm_url == val.rstrip("/"):
            return rule
        if kind == "domain" and norm_domain:
            clean_dom = val.lstrip(".")
            if norm_domain == clean_dom or norm_domain.endswith("." + clean_dom):
                return rule
        if kind == "channel" and norm_channel and norm_channel == val:
            return rule
    return None


def list_tenant_blocked_rules(db: Session, tenant_id: uuid.UUID) -> list[BlockedSourceRule]:
    rows = db.scalars(select(ClipBlockedSource).where(ClipBlockedSource.tenant_id == tenant_id)).all()
    return [BlockedSourceRule.from_row(r) for r in rows]


def check_sourced_clip_likeness_safety(
    operations: Sequence[str],
    *,
    pointer: str,
    consent_attestation: Mapping[str, Any] | None = None,
    has_real_person: bool = True,
) -> list[GuardrailIssue]:
    """Allow real-person likeness in news/commentary footage, but block deepfake/face-swap/voice-clone
    from sourced clips unless a valid explicit `ConsentAttestation` is supplied."""
    flagged = [op for op in operations if str(op).strip().lower().replace("-", "_") in FORBIDDEN_LIKENESS_OPS]
    if not flagged:
        return []
    if not has_real_person:
        return []
    if consent_attestation is not None:
        try:
            ConsentAttestation.model_validate(dict(consent_attestation))
            return []
        except ValidationError as exc:
            return [
                GuardrailIssue(
                    pointer=pointer,
                    code="likeness_consent_invalid",
                    rule="no_unconsented_likeness_manipulation",
                    setting="consent_attestation (valid ConsentAttestation required; cannot bypass via policy)",
                    message=(
                        f"operations {flagged} on a sourced clip depicting a real person have invalid "
                        f"consent_attestation: {exc.errors()[0]['msg']}"
                    ),
                )
            ]
    return [
        GuardrailIssue(
            pointer=pointer,
            code="likeness_manipulation_disallowed",
            rule="no_unconsented_likeness_manipulation",
            setting="consent_attestation (remove deepfake/face-swap/voice-clone op or supply ConsentAttestation)",
            message=(
                f"operations {flagged} (deepfake/face-swap/voice-clone) are disallowed on sourced clips "
                "depicting real people without documented ConsentAttestation"
            ),
        )
    ]


def _text_mentions_attribution(texts: Sequence[str], clip: SourcedClipInfo) -> bool:
    """True when at least one on-screen overlay mentions the clip's channel/owner or attribution string."""
    joined = " ".join(t.strip().lower() for t in texts if t and t.strip())
    if not joined:
        return False
    owner = clip.channel_owner.strip().lower()
    if owner and owner in joined:
        return True
    attr = clip.attribution_text.strip().lower()
    if attr and attr in joined:
        return True
    domain = clip.domain.strip().lower()
    return bool(domain and domain in joined)


def _is_full_repost(excerpt_ms: int, source_duration_ms: int | None, policy: GuardrailPolicy) -> bool:
    if source_duration_ms is None or source_duration_ms <= 0:
        return False
    ratio = excerpt_ms / float(source_duration_ms)
    return ratio >= policy.max_source_coverage_ratio or ratio >= 0.90


def validate_storyboard_clip_guardrails(
    storyboard: Mapping[str, Any] | Any,
    *,
    policy: GuardrailPolicy,
    clips_by_id: Mapping[str, SourcedClipInfo],
    blocked_sources: Sequence[BlockedSourceRule] = (),
) -> GuardrailValidationResult:
    """Validate a canonical Storyboard v1 or clip-sourcing draft against fair-use, takedown, and likeness rules."""
    if hasattr(storyboard, "model_dump"):
        storyboard = storyboard.model_dump(mode="json")
    errors: list[GuardrailIssue] = []
    warnings: list[str] = []

    raw_scenes = storyboard.get("scenes")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        errors.append(
            GuardrailIssue(
                pointer=json_pointer("scenes"),
                code="empty_scenes",
                rule="storyboard_scenes_required",
                setting="scenes",
                message="storyboard must contain at least one scene",
            )
        )
        return GuardrailValidationResult(valid=False, errors=errors, warnings=warnings, summary={})

    total_runtime_ms = 0
    unlicensed_runtime_ms = 0
    licensed_runtime_ms = 0
    sourced_scene_count = 0

    for idx, scene in enumerate(raw_scenes):
        if not isinstance(scene, Mapping):
            continue
        scene_ptr = json_pointer("scenes", idx)
        start_ms = int(scene.get("start_ms") or 0)
        end_ms = int(scene.get("end_ms") or 0)
        dur_ms = int(scene.get("duration_ms") or max(0, end_ms - start_ms))
        if dur_ms <= 0:
            dur_ms = 0
        total_runtime_ms += dur_ms

        visual = scene.get("visual") if isinstance(scene.get("visual"), Mapping) else {}
        asset_ref = visual.get("asset_ref") if isinstance(visual.get("asset_ref"), Mapping) else {}
        clip_ref = (
            visual.get("sourced_clip_id")
            or asset_ref.get("sourced_clip_id")
            or scene.get("sourced_clip_id")
            or (visual.get("clip_ref") or {}).get("sourced_clip_id")
            if isinstance(visual.get("clip_ref"), Mapping)
            else visual.get("sourced_clip_id") or asset_ref.get("sourced_clip_id") or scene.get("sourced_clip_id")
        )
        media_ref = visual.get("media_id") or asset_ref.get("media_id")
        clip: SourcedClipInfo | None = None
        if clip_ref and str(clip_ref) in clips_by_id:
            clip = clips_by_id[str(clip_ref)]
        elif media_ref:
            for cand in clips_by_id.values():
                if cand.media_id == str(media_ref):
                    clip = cand
                    break

        if clip is None:
            continue
        sourced_scene_count += 1

        # 1. Takedown check (non-overridable)
        if clip.taken_down:
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/visual",
                    code="source_taken_down",
                    rule="takedown_enforced",
                    setting="non-overridable (replace or remove the taken-down clip)",
                    message=f"clip {clip.clip_id} ({clip.source_url}) has been removed by a takedown record",
                )
            )

        # 2. Blocked source check
        blocked = match_blocked_source(
            blocked_sources,
            source_url=clip.source_url,
            domain=clip.domain,
            channel_owner=clip.channel_owner,
        )
        if blocked is not None:
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/visual",
                    code="source_blocked",
                    rule="blocked_source_enforced",
                    setting=f"DELETE /v1/clips/blocked-sources/{blocked.block_id}",
                    message=(
                        f"clip {clip.clip_id} matches blocked {blocked.match_kind} {blocked.value!r}"
                        + (f" ({blocked.reason})" if blocked.reason else "")
                    ),
                )
            )

        # 3. Real-person likeness manipulation check
        raw_ops = scene.get("operations") or visual.get("operations") or []
        if isinstance(raw_ops, list) and raw_ops:
            errors.extend(
                check_sourced_clip_likeness_safety(
                    [str(o) for o in raw_ops],
                    pointer=scene_ptr + "/operations",
                    consent_attestation=scene.get("consent_attestation")
                    if isinstance(scene.get("consent_attestation"), Mapping)
                    else None,
                    has_real_person=clip.has_real_person or True,
                )
            )

        # 4. Music-only check
        if clip.is_music_only and policy.block_music_only:
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/visual",
                    code="fair_use_no_music_only",
                    rule="block_music_only",
                    setting="PUT /v1/clips/policy {block_music_only: false}",
                    message=f"clip {clip.clip_id} is music-only and disallowed under block_music_only",
                )
            )

        overlay_texts: list[str] = []
        raw_overlays = scene.get("overlays") or []
        if isinstance(raw_overlays, list):
            for ov in raw_overlays:
                if isinstance(ov, Mapping):
                    txt = str(ov.get("text") or ov.get("label") or "").strip()
                    if txt:
                        overlay_texts.append(txt)
                elif isinstance(ov, str) and ov.strip():
                    overlay_texts.append(ov.strip())
        if isinstance(scene.get("attribution"), str) and scene["attribution"].strip():
            overlay_texts.append(scene["attribution"].strip())

        if clip.use_mode == "licensed":
            licensed_runtime_ms += dur_ms
            # CC-BY / CC-BY-SA always require attribution; other licensed clips follow policy
            needs_attr = normalize_license(clip.license_detected) in ATTRIBUTION_REQUIRED_LICENSES
            if needs_attr and not _text_mentions_attribution(overlay_texts, clip):
                errors.append(
                    GuardrailIssue(
                        pointer=scene_ptr + "/overlays",
                        code="licensed_attribution_required",
                        rule="creative_commons_attribution",
                        setting="add an on-screen overlay naming the creator/source",
                        message=(
                            f"licensed clip {clip.clip_id} ({clip.license_detected}) requires on-screen "
                            f"attribution mentioning {clip.channel_owner!r}"
                        ),
                    )
                )
            continue

        # --- fair_use_excerpt guardrails ---
        unlicensed_runtime_ms += dur_ms
        max_excerpt_ms = round(policy.max_excerpt_seconds * 1000)
        if dur_ms > max_excerpt_ms:
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/duration_ms",
                    code="fair_use_max_excerpt_seconds",
                    rule="max_excerpt_seconds",
                    setting="PUT /v1/clips/policy {max_excerpt_seconds}",
                    message=(
                        f"unlicensed excerpt duration {dur_ms / 1000:.2f}s exceeds tenant limit "
                        f"{policy.max_excerpt_seconds:.2f}s"
                    ),
                )
            )

        if policy.block_full_length_reposts and _is_full_repost(dur_ms, clip.source_duration_ms, policy):
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/visual",
                    code="fair_use_no_full_repost",
                    rule="block_full_length_reposts",
                    setting="PUT /v1/clips/policy {block_full_length_reposts, max_source_coverage_ratio}",
                    message=(
                        f"excerpt ({dur_ms / 1000:.2f}s) covers too much of source "
                        f"({(clip.source_duration_ms or 0) / 1000:.2f}s; max ratio "
                        f"{policy.max_source_coverage_ratio:.0%}) and looks like a full repost"
                    ),
                )
            )

        narration = str(scene.get("narration") or "").strip()
        if not narration and isinstance(scene.get("dialogue"), list):
            narration = " ".join(
                str(d.get("text") or "").strip() for d in scene["dialogue"] if isinstance(d, Mapping)
            ).strip()
        captions = scene.get("captions")
        has_captions = bool(captions) if isinstance(captions, (list, str)) else False
        commentary_overlays = [
            t
            for t in overlay_texts
            if t.lower() != clip.attribution_text.strip().lower() and not t.lower().startswith("source:")
        ]
        if policy.require_commentary_overlay and not (narration or has_captions or commentary_overlays):
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/narration",
                    code="fair_use_commentary_required",
                    rule="require_commentary_overlay",
                    setting="PUT /v1/clips/policy {require_commentary_overlay: false}",
                    message=(
                        f"unlicensed clip {clip.clip_id} must be overlaid with original narration, "
                        "captions, or on-screen commentary"
                    ),
                )
            )

        if policy.require_attribution_overlay and not _text_mentions_attribution(overlay_texts, clip):
            errors.append(
                GuardrailIssue(
                    pointer=scene_ptr + "/overlays",
                    code="fair_use_attribution_required",
                    rule="require_attribution_overlay",
                    setting="PUT /v1/clips/policy {require_attribution_overlay: false}",
                    message=(
                        f"unlicensed clip {clip.clip_id} requires an on-screen attribution overlay naming "
                        f"{clip.channel_owner!r} ({clip.platform})"
                    ),
                )
            )

    unlicensed_ratio = (unlicensed_runtime_ms / float(total_runtime_ms)) if total_runtime_ms > 0 else 0.0
    if unlicensed_runtime_ms > 0 and unlicensed_ratio > policy.max_unlicensed_ratio + 1e-9:
        errors.append(
            GuardrailIssue(
                pointer=json_pointer("scenes"),
                code="fair_use_max_unlicensed_ratio",
                rule="max_unlicensed_ratio",
                setting="PUT /v1/clips/policy {max_unlicensed_ratio}",
                message=(
                    f"total unlicensed footage is {unlicensed_ratio:.1%} of runtime "
                    f"({unlicensed_runtime_ms / 1000:.2f}s / {total_runtime_ms / 1000:.2f}s), "
                    f"exceeding tenant limit {policy.max_unlicensed_ratio:.1%}"
                ),
            )
        )

    return GuardrailValidationResult(
        valid=not errors,
        errors=errors,
        warnings=warnings,
        summary={
            "total_runtime_ms": total_runtime_ms,
            "sourced_scene_count": sourced_scene_count,
            "licensed_runtime_ms": licensed_runtime_ms,
            "unlicensed_runtime_ms": unlicensed_runtime_ms,
            "unlicensed_ratio": round(unlicensed_ratio, 4),
            "policy": policy.as_audit_dict(),
        },
    )


def _spans_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def validate_render_spec_clip_guardrails(
    spec: RenderSpec,
    *,
    db: Session,
    tenant_id: uuid.UUID,
) -> list[ValidationIssue]:
    """Validate a `RenderSpec` v1/v2 against tenant clip-sourcing guardrails & takedowns.

    Returns `[]` immediately when the render spec references no sourced clips.
    """
    upload_ids: set[uuid.UUID] = set()
    sha256s: set[str] = set()
    for track in spec.tracks:
        for clip in track.clips:
            if isinstance(clip, (VideoClipSpec, ImageClipSpec, AudioClipSpec)):
                if clip.upload_id is not None:
                    upload_ids.add(clip.upload_id)
                if clip.sha256:
                    sha256s.add(clip.sha256)

    if not upload_ids and not sha256s:
        return []

    rows: list[SourcedClip] = []
    if upload_ids:
        rows.extend(
            db.scalars(
                select(SourcedClip).where(
                    SourcedClip.tenant_id == tenant_id,
                    SourcedClip.upload_id.in_(upload_ids),
                )
            ).all()
        )
    if sha256s:
        seen = {r.id for r in rows}
        extra = db.scalars(
            select(SourcedClip).where(
                SourcedClip.tenant_id == tenant_id,
                SourcedClip.sha256.in_(sha256s),
            )
        ).all()
        for r in extra:
            if r.id not in seen:
                rows.append(r)
                seen.add(r.id)

    if not rows:
        return []

    by_upload: dict[uuid.UUID, SourcedClipInfo] = {}
    by_sha: dict[str, SourcedClipInfo] = {}
    for row in rows:
        info = SourcedClipInfo.from_row(row)
        if row.upload_id is not None:
            by_upload[row.upload_id] = info
        by_sha[row.sha256] = info

    policy = get_tenant_policy(db, tenant_id)
    blocked_rules = list_tenant_blocked_rules(db, tenant_id)
    total_runtime_ms = spec.effective_duration_ms()

    # Collect narration/commentary spans and text/attribution overlay spans across tracks.
    commentary_spans: list[tuple[int, int]] = []
    overlay_spans: list[tuple[int, int, str]] = []
    for track in spec.tracks:
        if track.muted:
            continue
        for clip in track.clips:
            if isinstance(clip, AudioClipSpec) and not clip.silence:
                # Non-sourced audio tracks count as original narration/commentary.
                if clip.upload_id not in by_upload and (clip.sha256 or "") not in by_sha:
                    commentary_spans.append((clip.start_ms, clip.end_ms))
            elif isinstance(clip, CaptionClipSpec):
                commentary_spans.append((clip.start_ms, clip.end_ms))
            elif isinstance(clip, TextClipSpec):
                text_blob = " ".join([clip.text, *clip.lines, clip.footer]).strip()
                overlay_spans.append((clip.start_ms, clip.end_ms, text_blob))
                if not text_blob.lower().startswith("source:"):
                    commentary_spans.append((clip.start_ms, clip.end_ms))
            elif isinstance(clip, MotionClipSpec):
                vars_blob = " ".join(clip.variables.values()).strip()
                if vars_blob:
                    overlay_spans.append((clip.start_ms, clip.end_ms, vars_blob))

    issues: list[GuardrailIssue] = []
    unlicensed_ms = 0
    max_excerpt_ms = round(policy.max_excerpt_seconds * 1000)

    for ti, track in enumerate(spec.tracks):
        for ci, clip in enumerate(track.clips):
            if not isinstance(clip, (VideoClipSpec, ImageClipSpec, AudioClipSpec)):
                continue
            sourced = (by_upload.get(clip.upload_id) if clip.upload_id is not None else None) or (
                by_sha.get(clip.sha256) if clip.sha256 else None
            )
            if sourced is None:
                continue

            clip_ptr = json_pointer("tracks", ti, "clips", ci)
            dur_ms = clip.effective_duration_ms

            if sourced.taken_down:
                issues.append(
                    GuardrailIssue(
                        pointer=clip_ptr,
                        code="source_taken_down",
                        rule="takedown_enforced",
                        setting="non-overridable (remove taken-down clip from spec)",
                        message=f"sourced clip {sourced.clip_id} has been taken down and cannot be rendered",
                    )
                )

            blocked = match_blocked_source(
                blocked_rules,
                source_url=sourced.source_url,
                domain=sourced.domain,
                channel_owner=sourced.channel_owner,
            )
            if blocked is not None:
                issues.append(
                    GuardrailIssue(
                        pointer=clip_ptr,
                        code="source_blocked",
                        rule="blocked_source_enforced",
                        setting=f"DELETE /v1/clips/blocked-sources/{blocked.block_id}",
                        message=(
                            f"sourced clip {sourced.clip_id} matches blocked {blocked.match_kind} {blocked.value!r}"
                        ),
                    )
                )

            if sourced.is_music_only and policy.block_music_only:
                issues.append(
                    GuardrailIssue(
                        pointer=clip_ptr,
                        code="fair_use_no_music_only",
                        rule="block_music_only",
                        setting="PUT /v1/clips/policy {block_music_only: false}",
                        message=f"sourced clip {sourced.clip_id} is music-only",
                    )
                )

            if sourced.use_mode == "fair_use_excerpt":
                unlicensed_ms += dur_ms
                if dur_ms > max_excerpt_ms:
                    issues.append(
                        GuardrailIssue(
                            pointer=clip_ptr + "/duration_ms",
                            code="fair_use_max_excerpt_seconds",
                            rule="max_excerpt_seconds",
                            setting="PUT /v1/clips/policy {max_excerpt_seconds}",
                            message=(
                                f"unlicensed excerpt duration {dur_ms / 1000:.2f}s exceeds tenant limit "
                                f"{policy.max_excerpt_seconds:.2f}s"
                            ),
                        )
                    )
                if policy.block_full_length_reposts and _is_full_repost(dur_ms, sourced.source_duration_ms, policy):
                    issues.append(
                        GuardrailIssue(
                            pointer=clip_ptr,
                            code="fair_use_no_full_repost",
                            rule="block_full_length_reposts",
                            setting="PUT /v1/clips/policy {block_full_length_reposts, max_source_coverage_ratio}",
                            message=f"sourced clip {sourced.clip_id} exceeds maximum source coverage ratio",
                        )
                    )
                if policy.require_commentary_overlay and not any(
                    _spans_overlap(clip.start_ms, clip.end_ms, s, e) for s, e in commentary_spans
                ):
                    issues.append(
                        GuardrailIssue(
                            pointer=clip_ptr,
                            code="fair_use_commentary_required",
                            rule="require_commentary_overlay",
                            setting="PUT /v1/clips/policy {require_commentary_overlay: false}",
                            message=(
                                f"unlicensed clip {sourced.clip_id} at {clip.start_ms}-{clip.end_ms} ms has no "
                                "overlapping original narration, captions, or commentary"
                            ),
                        )
                    )
                if policy.require_attribution_overlay:
                    overlapping_texts = [
                        txt for s, e, txt in overlay_spans if _spans_overlap(clip.start_ms, clip.end_ms, s, e)
                    ]
                    if not _text_mentions_attribution(overlapping_texts, sourced):
                        issues.append(
                            GuardrailIssue(
                                pointer=clip_ptr,
                                code="fair_use_attribution_required",
                                rule="require_attribution_overlay",
                                setting="PUT /v1/clips/policy {require_attribution_overlay: false}",
                                message=(
                                    f"unlicensed clip {sourced.clip_id} at {clip.start_ms}-{clip.end_ms} ms is "
                                    f"missing an on-screen attribution overlay naming {sourced.channel_owner!r}"
                                ),
                            )
                        )

    if total_runtime_ms > 0 and unlicensed_ms > 0:
        ratio = unlicensed_ms / float(total_runtime_ms)
        if ratio > policy.max_unlicensed_ratio + 1e-9:
            issues.append(
                GuardrailIssue(
                    pointer=json_pointer("tracks"),
                    code="fair_use_max_unlicensed_ratio",
                    rule="max_unlicensed_ratio",
                    setting="PUT /v1/clips/policy {max_unlicensed_ratio}",
                    message=(
                        f"total unlicensed footage is {ratio:.1%} of runtime, exceeding tenant limit "
                        f"{policy.max_unlicensed_ratio:.1%}"
                    ),
                )
            )

    return [issue.to_validation_issue() for issue in issues]
