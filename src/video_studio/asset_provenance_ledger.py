from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field

AssetRole = Literal["script", "voice", "visual", "music", "sfx"]
AssetOriginKind = Literal[
    "synthetic_ai",
    "licensed_stock",
    "original_upload",
    "public_domain",
]
IptcDigitalSourceType = Literal[
    "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia",
    "http://cv.iptc.org/newscodes/digitalsourcetype/compositeWithTrainedAlgorithmicMedia",
    "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture",
]
ClearanceViolationCode = Literal[
    "non_commercial_license",
    "youtube_monetization_uncleared",
    "derivatives_prohibited",
    "license_expired",
    "missing_attribution",
]

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_GENESIS_HASH = "0" * 64

IPTC_TRAINED_ALGORITHMIC_MEDIA: IptcDigitalSourceType = (
    "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
)
IPTC_COMPOSITE_ALGORITHMIC_MEDIA: IptcDigitalSourceType = (
    "http://cv.iptc.org/newscodes/digitalsourcetype/compositeWithTrainedAlgorithmicMedia"
)
IPTC_DIGITAL_CAPTURE: IptcDigitalSourceType = "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture"

_NON_COMMERCIAL_LICENSE_KINDS = frozenset(
    {
        "editorial_only",
        "non_commercial",
        "personal_only",
        "personal_stream_only",
        "trial_watermark_only",
    }
)


class AssetProvenanceValidationError(ValueError):
    """Raised when provenance schemas, Ed25519 signatures, symlinks, or hash chains fail."""

    status_code: int = 422

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class AssetProvenanceNotFoundError(LookupError):
    """Raised when a provenance bundle entry does not exist or belongs to another tenant."""

    status_code: int = 404

    def __init__(self, detail: str, *, status_code: int = 404) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class ProvenanceAssetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str
    role: AssetRole
    origin_kind: AssetOriginKind
    provider: str
    model_id: str | None = None
    sha256: str
    timeline_start_s: float
    timeline_end_s: float
    license_spdx_or_kind: str
    license_id: str | None = None
    license_expires_at: datetime | str | None = None
    commercial_use_allowed: bool = True
    youtube_monetization_cleared: bool = True
    allows_derivatives: bool = True
    is_cropped_or_edited: bool = True
    requires_attribution: bool = False
    attribution_line: str | None = None
    realistic_depiction: bool = False


class ProvenanceAssetRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str
    role: AssetRole
    origin_kind: AssetOriginKind
    provider: str
    model_id: str | None = None
    sha256: str
    timeline_start_s: float
    timeline_end_s: float
    license_spdx_or_kind: str
    license_id: str | None = None
    license_expires_at_utc: str | None = None
    commercial_use_allowed: bool = True
    youtube_monetization_cleared: bool = True
    allows_derivatives: bool = True
    is_cropped_or_edited: bool = True
    requires_attribution: bool = False
    attribution_line: str | None = None
    realistic_depiction: bool = False


class ProvenanceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    tenant_id: str
    project_id: str
    assets: list[ProvenanceAssetRecord]
    iptc_digital_source_type: IptcDigitalSourceType
    requires_youtube_synthetic_disclosure: bool
    eu_ai_act_art50_machine_readable: dict[str, Any]
    attribution_credits_block: str
    created_at: str


class RightsClearanceViolation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str
    role: AssetRole
    code: ClearanceViolationCode
    detail: str


class RightsClearanceResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cleared: bool
    publish_at_utc: str
    checked_asset_count: int
    violations: list[RightsClearanceViolation] = Field(default_factory=list)


class SignedProvenanceBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_id: str
    manifest: ProvenanceManifest
    output_video_sha256: str
    algorithm: Literal["Ed25519"] = "Ed25519"
    key_thumbprint_sha256: str
    public_key_b64url: str
    signed_at: str
    signature_b64url: str


class OverlappingDisputeAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str
    role: AssetRole
    origin_kind: AssetOriginKind
    provider: str
    model_id: str | None = None
    sha256: str
    license_spdx_or_kind: str
    license_id: str | None = None
    youtube_monetization_cleared: bool
    overlap_start_s: float
    overlap_end_s: float
    overlap_duration_s: float


class ContentIdDisputePacket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    tenant_id: str
    project_id: str
    video_id: str | None = None
    claim_start_s: float
    claim_end_s: float
    overlapping_assets: list[OverlappingDisputeAsset]
    dispute_statement: str
    generated_at: str


class ProvenanceLedgerEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    seq_no: int
    prev_entry_hash: str
    entry_hash: str
    bundle_id: str
    manifest_id: str
    output_video_sha256: str
    key_thumbprint_sha256: str
    appended_at: str
    bundle: SignedProvenanceBundle


class LedgerChainAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    valid: bool
    entry_count: int
    head_entry_hash: str


def _ensure_finite_non_negative(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise AssetProvenanceValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval < 0.0:
        raise AssetProvenanceValidationError(f"{name} must be >= 0.")
    return fval


def _ensure_finite_positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise AssetProvenanceValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval <= 0.0:
        raise AssetProvenanceValidationError(f"{name} must be > 0.")
    return fval


def _normalize_sha256(digest: str, field_name: str) -> str:
    cleaned = digest.strip().lower()
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise AssetProvenanceValidationError(f"{field_name} must be a 64-char hex SHA-256 digest.")
    return cleaned


def _parse_utc_timestamp(value: datetime | str, field_name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise AssetProvenanceValidationError(f"Invalid ISO-8601 timestamp for {field_name}: '{value}'.") from exc
    else:
        raise AssetProvenanceValidationError(f"Unsupported timestamp type for {field_name}.")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(token: str, field_name: str) -> bytes:
    cleaned = token.strip()
    if not cleaned:
        raise AssetProvenanceValidationError(f"{field_name} cannot be empty.")
    pad = "=" * ((4 - (len(cleaned) % 4)) % 4)
    try:
        return base64.urlsafe_b64decode(cleaned + pad)
    except Exception as exc:
        raise AssetProvenanceValidationError(f"Invalid base64url encoding in {field_name}.") from exc


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    if not candidate.is_symlink():
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path) -> None:
    if path.is_symlink():
        raise AssetProvenanceValidationError(f"Symlink path rejected: {path}")
    for ancestor in path.parents:
        if _is_macos_private_root_symlink(ancestor):
            continue
        if ancestor.is_symlink():
            raise AssetProvenanceValidationError(f"Symlink ancestor directory rejected: {ancestor}")


def hash_media_file_safe(path: Path | str) -> str:
    """Compute streaming SHA-256 over a media file using `O_NOFOLLOW` symlink protection."""
    target = Path(path)
    _reject_symlink_chain(target)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise AssetProvenanceValidationError(f"Unsafe or unreadable file '{target}': {exc}") from exc
    hasher = hashlib.sha256()
    try:
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            hasher.update(chunk)
    finally:
        os.close(fd)
    return hasher.hexdigest()


def write_json_bundle_safe(path: Path | str, payload_json: str) -> Path:
    """Write a provenance JSON artifact safely without following symlinks."""
    target = Path(path)
    _reject_symlink_chain(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_chain(target.parent)

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o644)
    except OSError as exc:
        raise AssetProvenanceValidationError(f"Unsafe output path '{target}': {exc}") from exc
    data = payload_json.encode("utf-8")
    try:
        offset = 0
        while offset < len(data):
            written = os.write(fd, data[offset:])
            if written <= 0:
                raise AssetProvenanceValidationError(f"Short write to '{target}'.")
            offset += written
    finally:
        os.close(fd)
    return target


def build_provenance_manifest(
    *,
    tenant_id: str,
    project_id: str,
    assets: Sequence[ProvenanceAssetInput | Mapping[str, Any]],
    manifest_id: str | None = None,
) -> ProvenanceManifest:
    """Build an IPTC / EU AI Act Art. 50 classified provenance manifest and deduplicated credits block."""
    t_id = tenant_id.strip()
    p_id = project_id.strip()
    if not t_id or not p_id:
        raise AssetProvenanceValidationError("tenant_id and project_id must be non-empty.")
    if not assets:
        raise AssetProvenanceValidationError("assets must contain at least one timeline asset.")

    records: list[ProvenanceAssetRecord] = []
    seen_ids: set[str] = set()
    credits_lines: list[str] = []
    seen_credits: set[str] = set()

    for raw in assets:
        item = raw if isinstance(raw, ProvenanceAssetInput) else ProvenanceAssetInput.model_validate(dict(raw))
        a_id = item.asset_id.strip()
        if not a_id or a_id in seen_ids:
            raise AssetProvenanceValidationError(f"Empty or duplicate asset_id '{item.asset_id}'.")
        seen_ids.add(a_id)

        provider_clean = item.provider.strip()
        lic_kind_clean = item.license_spdx_or_kind.strip()
        if not provider_clean or not lic_kind_clean:
            raise AssetProvenanceValidationError(
                f"Asset '{a_id}' must specify non-empty provider and license_spdx_or_kind."
            )

        t_start = _ensure_finite_non_negative(item.timeline_start_s, f"asset[{a_id}].timeline_start_s")
        t_end = _ensure_finite_positive(item.timeline_end_s, f"asset[{a_id}].timeline_end_s")
        if t_end <= t_start:
            raise AssetProvenanceValidationError(
                f"Asset '{a_id}' timeline_end_s ({t_end}) <= timeline_start_s ({t_start})."
            )

        norm_sha = _normalize_sha256(item.sha256, f"asset[{a_id}].sha256")
        expires_iso = (
            _parse_utc_timestamp(item.license_expires_at, f"asset[{a_id}].license_expires_at").isoformat()
            if item.license_expires_at is not None
            else None
        )
        attr_clean = item.attribution_line.strip() if item.attribution_line else None
        if (item.requires_attribution or lic_kind_clean.upper().startswith("CC-BY")) and attr_clean:
            if attr_clean not in seen_credits:
                seen_credits.add(attr_clean)
                credits_lines.append(attr_clean)

        records.append(
            ProvenanceAssetRecord(
                asset_id=a_id,
                role=item.role,
                origin_kind=item.origin_kind,
                provider=provider_clean,
                model_id=item.model_id.strip() if item.model_id else None,
                sha256=norm_sha,
                timeline_start_s=round(t_start, 6),
                timeline_end_s=round(t_end, 6),
                license_spdx_or_kind=lic_kind_clean,
                license_id=item.license_id.strip() if item.license_id else None,
                license_expires_at_utc=expires_iso,
                commercial_use_allowed=item.commercial_use_allowed,
                youtube_monetization_cleared=item.youtube_monetization_cleared,
                allows_derivatives=item.allows_derivatives,
                is_cropped_or_edited=item.is_cropped_or_edited,
                requires_attribution=item.requires_attribution,
                attribution_line=attr_clean,
                realistic_depiction=item.realistic_depiction,
            )
        )

    synthetic_assets = [r for r in records if r.origin_kind == "synthetic_ai"]
    non_synthetic_assets = [r for r in records if r.origin_kind != "synthetic_ai"]

    if synthetic_assets and not non_synthetic_assets:
        iptc_source: IptcDigitalSourceType = IPTC_TRAINED_ALGORITHMIC_MEDIA
    elif synthetic_assets and non_synthetic_assets:
        iptc_source = IPTC_COMPOSITE_ALGORITHMIC_MEDIA
    else:
        iptc_source = IPTC_DIGITAL_CAPTURE

    requires_yt_disclosure = any(
        r.origin_kind == "synthetic_ai" and r.role in ("voice", "visual") and r.realistic_depiction for r in records
    )

    ai_models_dedup: list[dict[str, str]] = []
    seen_model_tuples: set[tuple[str, str, str]] = set()
    for r in synthetic_assets:
        tup = (r.provider, r.model_id or "unspecified", r.role)
        if tup not in seen_model_tuples:
            seen_model_tuples.add(tup)
            ai_models_dedup.append(
                {
                    "provider": tup[0],
                    "model_id": tup[1],
                    "role": tup[2],
                }
            )

    eu_art50_payload: dict[str, Any] = {
        "schema_version": "eu.ai_act.art50.v1",
        "contains_ai_generated_content": bool(synthetic_assets),
        "iptc_digital_source_type": iptc_source,
        "synthetic_asset_ids": [r.asset_id for r in synthetic_assets],
        "ai_providers_and_models": ai_models_dedup,
        "requires_realistic_synthetic_disclosure": requires_yt_disclosure,
    }

    m_id = (manifest_id or f"provm_{uuid.uuid4().hex}").strip()
    return ProvenanceManifest(
        manifest_id=m_id,
        tenant_id=t_id,
        project_id=p_id,
        assets=records,
        iptc_digital_source_type=iptc_source,
        requires_youtube_synthetic_disclosure=requires_yt_disclosure,
        eu_ai_act_art50_machine_readable=eu_art50_payload,
        attribution_credits_block="\n".join(credits_lines),
        created_at=datetime.now(UTC).isoformat(),
    )


def _license_tokens_upper(license_spdx_or_kind: str) -> set[str]:
    return {tok for tok in re.split(r"[-_.\s/]+", license_spdx_or_kind.upper()) if tok}


def verify_publish_rights_clearance(
    manifest: ProvenanceManifest,
    *,
    publish_at: datetime | str,
    video_description: str,
    require_commercial_use: bool = True,
    require_youtube_monetization: bool = True,
) -> RightsClearanceResult:
    """Evaluate all manifest assets against `publish_at` UTC and `video_description` rights rules."""
    pub_utc = _parse_utc_timestamp(publish_at, "publish_at")
    violations: list[RightsClearanceViolation] = []

    for asset in manifest.assets:
        lic_tokens = _license_tokens_upper(asset.license_spdx_or_kind)
        lic_lower = asset.license_spdx_or_kind.lower()

        # 1. Commercial rights check
        is_nc_spdx = "NC" in lic_tokens or lic_lower in _NON_COMMERCIAL_LICENSE_KINDS
        if require_commercial_use and (not asset.commercial_use_allowed or is_nc_spdx):
            violations.append(
                RightsClearanceViolation(
                    asset_id=asset.asset_id,
                    role=asset.role,
                    code="non_commercial_license",
                    detail=(
                        f"Asset '{asset.asset_id}' carries non-commercial restriction ('{asset.license_spdx_or_kind}')."
                    ),
                )
            )

        # 2. YouTube monetization / Content-ID clearance check
        if require_youtube_monetization and not asset.youtube_monetization_cleared:
            violations.append(
                RightsClearanceViolation(
                    asset_id=asset.asset_id,
                    role=asset.role,
                    code="youtube_monetization_uncleared",
                    detail=(
                        f"Asset '{asset.asset_id}' ({asset.role} from {asset.provider}) is not "
                        "cleared for YouTube monetization / Content-ID."
                    ),
                )
            )

        # 3. No-Derivatives check for edited/composited timeline assets
        is_nd_spdx = "ND" in lic_tokens
        if asset.is_cropped_or_edited and (not asset.allows_derivatives or is_nd_spdx):
            violations.append(
                RightsClearanceViolation(
                    asset_id=asset.asset_id,
                    role=asset.role,
                    code="derivatives_prohibited",
                    detail=(
                        f"Asset '{asset.asset_id}' prohibits derivative adaptation "
                        f"('{asset.license_spdx_or_kind}') inside an edited video."
                    ),
                )
            )

        # 4. License expiration check against publish_at UTC
        if asset.license_expires_at_utc is not None:
            exp_utc = _parse_utc_timestamp(asset.license_expires_at_utc, "license_expires_at_utc")
            if exp_utc <= pub_utc:
                violations.append(
                    RightsClearanceViolation(
                        asset_id=asset.asset_id,
                        role=asset.role,
                        code="license_expired",
                        detail=(
                            f"Asset '{asset.asset_id}' license expired at {exp_utc.isoformat()} "
                            f"(<= publish_at {pub_utc.isoformat()})."
                        ),
                    )
                )

        # 5. Attribution presence check in video_description
        needs_credit = asset.requires_attribution or ("CC" in lic_tokens and "BY" in lic_tokens)
        if needs_credit:
            if not asset.attribution_line or asset.attribution_line not in video_description:
                violations.append(
                    RightsClearanceViolation(
                        asset_id=asset.asset_id,
                        role=asset.role,
                        code="missing_attribution",
                        detail=(
                            f"Required attribution for '{asset.asset_id}' "
                            f"({asset.attribution_line or 'missing attribution_line'}) "
                            "is absent from video_description."
                        ),
                    )
                )

    return RightsClearanceResult(
        cleared=len(violations) == 0,
        publish_at_utc=pub_utc.isoformat(),
        checked_asset_count=len(manifest.assets),
        violations=violations,
    )


def compute_ed25519_jwk_thumbprint(public_key: Ed25519PublicKey) -> str:
    """Compute RFC 7638 / RFC 8037 SHA-256 JWK thumbprint hex for an Ed25519 public key."""
    if not isinstance(public_key, Ed25519PublicKey):
        raise AssetProvenanceValidationError("Expected an Ed25519PublicKey instance.")
    raw_pub = public_key.public_bytes_raw()
    jwk_canonical = json.dumps(
        {
            "crv": "Ed25519",
            "kty": "OKP",
            "x": _b64url_encode(raw_pub),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(jwk_canonical).hexdigest()


def _canonical_bundle_signing_bytes(
    *,
    bundle_id: str,
    manifest: ProvenanceManifest,
    output_video_sha256: str,
    key_thumbprint_sha256: str,
    public_key_b64url: str,
    signed_at: str,
) -> bytes:
    payload = {
        "schema": "filmfusion.provenance.ed25519.v1",
        "bundle_id": bundle_id,
        "manifest": manifest.model_dump(mode="json"),
        "output_video_sha256": output_video_sha256,
        "key_thumbprint_sha256": key_thumbprint_sha256,
        "public_key_b64url": public_key_b64url,
        "signed_at": signed_at,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_provenance_bundle(
    manifest: ProvenanceManifest,
    *,
    output_video_sha256: str,
    private_key: Ed25519PrivateKey,
    bundle_id: str | None = None,
) -> SignedProvenanceBundle:
    """Sign a provenance manifest + output video SHA-256 with Ed25519 (zero private-key serialization)."""
    if not isinstance(private_key, Ed25519PrivateKey):
        raise AssetProvenanceValidationError("private_key must be an Ed25519PrivateKey.")
    norm_video_sha = _normalize_sha256(output_video_sha256, "output_video_sha256")

    pub_key = private_key.public_key()
    pub_b64 = _b64url_encode(pub_key.public_bytes_raw())
    thumbprint = compute_ed25519_jwk_thumbprint(pub_key)
    b_id = (bundle_id or f"provb_{uuid.uuid4().hex}").strip()
    signed_at = datetime.now(UTC).isoformat()

    signing_bytes = _canonical_bundle_signing_bytes(
        bundle_id=b_id,
        manifest=manifest,
        output_video_sha256=norm_video_sha,
        key_thumbprint_sha256=thumbprint,
        public_key_b64url=pub_b64,
        signed_at=signed_at,
    )
    sig_raw = private_key.sign(signing_bytes)
    return SignedProvenanceBundle(
        bundle_id=b_id,
        manifest=manifest,
        output_video_sha256=norm_video_sha,
        algorithm="Ed25519",
        key_thumbprint_sha256=thumbprint,
        public_key_b64url=pub_b64,
        signed_at=signed_at,
        signature_b64url=_b64url_encode(sig_raw),
    )


def verify_provenance_bundle(
    bundle: SignedProvenanceBundle,
    public_key: Ed25519PublicKey | None = None,
) -> bool:
    """Verify Ed25519 provenance attestation using ONLY public key material (`422` on failure)."""
    _normalize_sha256(bundle.output_video_sha256, "output_video_sha256")
    embedded_pub_bytes = _b64url_decode(bundle.public_key_b64url, "public_key_b64url")
    if len(embedded_pub_bytes) != 32:
        raise AssetProvenanceValidationError("Invalid Ed25519 public_key_b64url length.")

    embedded_pub = Ed25519PublicKey.from_public_bytes(embedded_pub_bytes)
    embedded_thumb = compute_ed25519_jwk_thumbprint(embedded_pub)
    if not hmac.compare_digest(embedded_thumb, bundle.key_thumbprint_sha256):
        raise AssetProvenanceValidationError("Embedded public key does not match key_thumbprint_sha256.")

    active_pub = public_key if public_key is not None else embedded_pub
    if not isinstance(active_pub, Ed25519PublicKey):
        raise AssetProvenanceValidationError("public_key must be an Ed25519PublicKey.")

    expected_thumb = compute_ed25519_jwk_thumbprint(active_pub)
    if not hmac.compare_digest(expected_thumb, bundle.key_thumbprint_sha256):
        raise AssetProvenanceValidationError("Provided Ed25519PublicKey thumbprint does not match bundle signer.")

    sig_bytes = _b64url_decode(bundle.signature_b64url, "signature_b64url")
    signing_bytes = _canonical_bundle_signing_bytes(
        bundle_id=bundle.bundle_id,
        manifest=bundle.manifest,
        output_video_sha256=bundle.output_video_sha256,
        key_thumbprint_sha256=bundle.key_thumbprint_sha256,
        public_key_b64url=bundle.public_key_b64url,
        signed_at=bundle.signed_at,
    )
    try:
        active_pub.verify(sig_bytes, signing_bytes)
    except InvalidSignature as exc:
        raise AssetProvenanceValidationError(
            f"Ed25519 signature verification failed for bundle '{bundle.bundle_id}'."
        ) from exc
    return True


def _format_mmss(seconds: float) -> str:
    total_ms = max(0, round(seconds * 1000))
    mins = total_ms // 60_000
    secs = (total_ms % 60_000) / 1000.0
    return f"{mins:02d}:{secs:05.2f}"


def export_content_id_dispute_packet(
    manifest: ProvenanceManifest,
    claim_start_s: float,
    claim_end_s: float,
    *,
    video_id: str | None = None,
) -> ContentIdDisputePacket:
    """Extract overlapping licensed/synthetic assets and generate a YouTube Content-ID appeal packet."""
    c_start = _ensure_finite_non_negative(claim_start_s, "claim_start_s")
    c_end = _ensure_finite_positive(claim_end_s, "claim_end_s")
    if c_end <= c_start:
        raise AssetProvenanceValidationError("claim_end_s must be > claim_start_s.")

    overlaps: list[OverlappingDisputeAsset] = []
    for asset in manifest.assets:
        ov_start = max(c_start, asset.timeline_start_s)
        ov_end = min(c_end, asset.timeline_end_s)
        if ov_end > ov_start + 1e-9:
            overlaps.append(
                OverlappingDisputeAsset(
                    asset_id=asset.asset_id,
                    role=asset.role,
                    origin_kind=asset.origin_kind,
                    provider=asset.provider,
                    model_id=asset.model_id,
                    sha256=asset.sha256,
                    license_spdx_or_kind=asset.license_spdx_or_kind,
                    license_id=asset.license_id,
                    youtube_monetization_cleared=asset.youtube_monetization_cleared,
                    overlap_start_s=round(ov_start, 6),
                    overlap_end_s=round(ov_end, 6),
                    overlap_duration_s=round(ov_end - ov_start, 6),
                )
            )

    lines = [
        "YouTube Studio Content-ID Rights & Provenance Dispute Statement",
        f"Manifest ID: {manifest.manifest_id} | Project ID: {manifest.project_id}",
        f"Claimed Window: {_format_mmss(c_start)} - {_format_mmss(c_end)} ({c_start:.2f}s..{c_end:.2f}s)",
    ]
    if video_id:
        lines.append(f"Video ID: {video_id.strip()}")
    lines.append("Constituent Cleared Assets in Claimed Segment:")
    if not overlaps:
        lines.append("- No third-party media assets active in the claimed window.")
    else:
        for ov in overlaps:
            lic_ref = f", License ID: {ov.license_id}" if ov.license_id else ""
            model_ref = f" ({ov.model_id})" if ov.model_id else ""
            lines.append(
                f"- [{ov.role.upper()}] {ov.asset_id} | Origin: {ov.origin_kind} via {ov.provider}{model_ref} | "
                f"License: {ov.license_spdx_or_kind}{lic_ref} | SHA-256: {ov.sha256} | "
                f"Overlap: {ov.overlap_start_s:.2f}s-{ov.overlap_end_s:.2f}s"
            )

    return ContentIdDisputePacket(
        manifest_id=manifest.manifest_id,
        tenant_id=manifest.tenant_id,
        project_id=manifest.project_id,
        video_id=video_id.strip() if video_id else None,
        claim_start_s=round(c_start, 6),
        claim_end_s=round(c_end, 6),
        overlapping_assets=overlaps,
        dispute_statement="\n".join(lines),
        generated_at=datetime.now(UTC).isoformat(),
    )


def _compute_ledger_entry_hash(
    *,
    tenant_id: str,
    seq_no: int,
    prev_entry_hash: str,
    bundle_id: str,
    manifest_id: str,
    output_video_sha256: str,
    key_thumbprint_sha256: str,
    signature_b64url: str,
    bundle_json: str,
    appended_at: str,
) -> str:
    canonical = json.dumps(
        {
            "tenant_id": tenant_id,
            "seq_no": int(seq_no),
            "prev_entry_hash": prev_entry_hash,
            "bundle_id": bundle_id,
            "manifest_id": manifest_id,
            "output_video_sha256": output_video_sha256,
            "key_thumbprint_sha256": key_thumbprint_sha256,
            "signature_b64url": signature_b64url,
            "bundle_json": bundle_json,
            "appended_at": appended_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class AssetProvenanceStore:
    """Append-only, per-tenant SHA-256 hash-chained SQLite WAL store for Ed25519 provenance bundles."""

    def __init__(self, *, db_path: Path | str) -> None:
        target = Path(db_path)
        _reject_symlink_chain(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_chain(target.parent)

        self._db_path = target
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        _reject_symlink_chain(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def inspect_pragmas(self) -> dict[str, int | str]:
        with self._connect() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        return {
            "journal_mode": journal_mode,
            "busy_timeout": busy_timeout,
            "foreign_keys": foreign_keys,
        }

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provenance_ledger_entries (
                    tenant_id TEXT NOT NULL,
                    seq_no INTEGER NOT NULL,
                    prev_entry_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    bundle_id TEXT NOT NULL UNIQUE,
                    manifest_id TEXT NOT NULL,
                    output_video_sha256 TEXT NOT NULL,
                    key_thumbprint_sha256 TEXT NOT NULL,
                    signature_b64url TEXT NOT NULL,
                    bundle_json TEXT NOT NULL,
                    appended_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, seq_no)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_provenance_ledger_tenant_bundle
                ON provenance_ledger_entries (tenant_id, bundle_id);
                """
            )
            conn.commit()

    def append_bundle(self, bundle: SignedProvenanceBundle) -> ProvenanceLedgerEntry:
        verify_provenance_bundle(bundle)
        tenant_id = bundle.manifest.tenant_id.strip()
        if not tenant_id:
            raise AssetProvenanceValidationError("bundle.manifest.tenant_id cannot be empty.")

        bundle_json = json.dumps(
            bundle.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        appended_at = datetime.now(UTC).isoformat()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            head_row = conn.execute(
                """
                SELECT seq_no, entry_hash
                FROM provenance_ledger_entries
                WHERE tenant_id = ?
                ORDER BY seq_no DESC
                LIMIT 1
                """,
                (tenant_id,),
            ).fetchone()

            if head_row is None:
                next_seq = 1
                prev_hash = _GENESIS_HASH
            else:
                next_seq = int(head_row["seq_no"]) + 1
                prev_hash = str(head_row["entry_hash"])

            entry_hash = _compute_ledger_entry_hash(
                tenant_id=tenant_id,
                seq_no=next_seq,
                prev_entry_hash=prev_hash,
                bundle_id=bundle.bundle_id,
                manifest_id=bundle.manifest.manifest_id,
                output_video_sha256=bundle.output_video_sha256,
                key_thumbprint_sha256=bundle.key_thumbprint_sha256,
                signature_b64url=bundle.signature_b64url,
                bundle_json=bundle_json,
                appended_at=appended_at,
            )

            try:
                conn.execute(
                    """
                    INSERT INTO provenance_ledger_entries (
                        tenant_id, seq_no, prev_entry_hash, entry_hash,
                        bundle_id, manifest_id, output_video_sha256,
                        key_thumbprint_sha256, signature_b64url,
                        bundle_json, appended_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tenant_id,
                        next_seq,
                        prev_hash,
                        entry_hash,
                        bundle.bundle_id,
                        bundle.manifest.manifest_id,
                        bundle.output_video_sha256,
                        bundle.key_thumbprint_sha256,
                        bundle.signature_b64url,
                        bundle_json,
                        appended_at,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise AssetProvenanceValidationError(
                    f"Duplicate bundle_id '{bundle.bundle_id}' in provenance ledger."
                ) from exc
            conn.commit()

        return ProvenanceLedgerEntry(
            tenant_id=tenant_id,
            seq_no=next_seq,
            prev_entry_hash=prev_hash,
            entry_hash=entry_hash,
            bundle_id=bundle.bundle_id,
            manifest_id=bundle.manifest.manifest_id,
            output_video_sha256=bundle.output_video_sha256,
            key_thumbprint_sha256=bundle.key_thumbprint_sha256,
            appended_at=appended_at,
            bundle=bundle,
        )

    def _row_to_verified_entry(
        self,
        row: sqlite3.Row,
        *,
        public_key: Ed25519PublicKey | None = None,
    ) -> ProvenanceLedgerEntry:
        bundle_json = str(row["bundle_json"])
        recomputed_hash = _compute_ledger_entry_hash(
            tenant_id=str(row["tenant_id"]),
            seq_no=int(row["seq_no"]),
            prev_entry_hash=str(row["prev_entry_hash"]),
            bundle_id=str(row["bundle_id"]),
            manifest_id=str(row["manifest_id"]),
            output_video_sha256=str(row["output_video_sha256"]),
            key_thumbprint_sha256=str(row["key_thumbprint_sha256"]),
            signature_b64url=str(row["signature_b64url"]),
            bundle_json=bundle_json,
            appended_at=str(row["appended_at"]),
        )
        if not hmac.compare_digest(recomputed_hash, str(row["entry_hash"])):
            raise AssetProvenanceValidationError(
                f"Ledger entry_hash mismatch on seq_no={row['seq_no']} for tenant '{row['tenant_id']}'."
            )

        try:
            bundle = SignedProvenanceBundle.model_validate(json.loads(bundle_json))
        except Exception as exc:
            raise AssetProvenanceValidationError(f"Corrupted bundle_json in ledger: {exc}") from exc

        if (
            bundle.bundle_id != str(row["bundle_id"])
            or bundle.output_video_sha256 != str(row["output_video_sha256"])
            or bundle.manifest.tenant_id != str(row["tenant_id"])
        ):
            raise AssetProvenanceValidationError("Ledger metadata columns diverge from signed bundle.")

        verify_provenance_bundle(bundle, public_key=public_key)
        return ProvenanceLedgerEntry(
            tenant_id=str(row["tenant_id"]),
            seq_no=int(row["seq_no"]),
            prev_entry_hash=str(row["prev_entry_hash"]),
            entry_hash=str(row["entry_hash"]),
            bundle_id=bundle.bundle_id,
            manifest_id=bundle.manifest.manifest_id,
            output_video_sha256=bundle.output_video_sha256,
            key_thumbprint_sha256=bundle.key_thumbprint_sha256,
            appended_at=str(row["appended_at"]),
            bundle=bundle,
        )

    def get_entry(
        self,
        tenant_id: str,
        bundle_id: str,
        *,
        public_key: Ed25519PublicKey | None = None,
    ) -> ProvenanceLedgerEntry:
        t_id = tenant_id.strip()
        b_id = bundle_id.strip()
        if not t_id or not b_id:
            raise AssetProvenanceValidationError("tenant_id and bundle_id must be non-empty.")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT tenant_id, seq_no, prev_entry_hash, entry_hash,
                       bundle_id, manifest_id, output_video_sha256,
                       key_thumbprint_sha256, signature_b64url,
                       bundle_json, appended_at
                FROM provenance_ledger_entries
                WHERE tenant_id = ? AND bundle_id = ?
                """,
                (t_id, b_id),
            ).fetchone()
        if row is None:
            raise AssetProvenanceNotFoundError(f"Provenance bundle '{b_id}' not found.")
        return self._row_to_verified_entry(row, public_key=public_key)

    def verify_tenant_ledger_chain(
        self,
        tenant_id: str,
        *,
        public_key: Ed25519PublicKey | None = None,
    ) -> LedgerChainAudit:
        """Verify contiguous sequence numbers, SHA-256 hash links, and Ed25519 signatures for a tenant."""
        t_id = tenant_id.strip()
        if not t_id:
            raise AssetProvenanceValidationError("tenant_id must be non-empty.")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT tenant_id, seq_no, prev_entry_hash, entry_hash,
                       bundle_id, manifest_id, output_video_sha256,
                       key_thumbprint_sha256, signature_b64url,
                       bundle_json, appended_at
                FROM provenance_ledger_entries
                WHERE tenant_id = ?
                ORDER BY seq_no ASC
                """,
                (t_id,),
            ).fetchall()

        expected_prev = _GENESIS_HASH
        for expected_seq, row in enumerate(rows, start=1):
            actual_seq = int(row["seq_no"])
            if actual_seq != expected_seq:
                raise AssetProvenanceValidationError(
                    f"Ledger sequence gap/deletion detected for tenant '{t_id}': "
                    f"expected seq_no={expected_seq}, got {actual_seq}."
                )
            if not hmac.compare_digest(str(row["prev_entry_hash"]), expected_prev):
                raise AssetProvenanceValidationError(
                    f"Broken prev_entry_hash link at seq_no={actual_seq} for tenant '{t_id}'."
                )
            verified_entry = self._row_to_verified_entry(row, public_key=public_key)
            expected_prev = verified_entry.entry_hash

        return LedgerChainAudit(
            tenant_id=t_id,
            valid=True,
            entry_count=len(rows),
            head_entry_hash=expected_prev,
        )
