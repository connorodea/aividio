"""Multi-tenant workspace models, validators, and constant-time `cb_` API key primitives."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import asdict, dataclass
from typing import Literal

DEFAULT_TENANT_ID = "default"
API_KEY_PREFIX = "cb_"
PlanTier = Literal["free", "pro", "studio"]
VALID_PLANS: tuple[PlanTier, ...] = ("free", "pro", "studio")

SAFE_TENANT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
SAFE_KEY_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{3,62}$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def validate_tenant_id(raw: str) -> str:
    """Validate a workspace `tenant_id` against traversal, whitespace, or control chars."""
    cleaned = (raw or "").strip()
    if not cleaned or not SAFE_TENANT_ID.fullmatch(cleaned):
        raise ValueError("tenant_id must match ^[a-z0-9][a-z0-9_-]{0,62}$")
    return cleaned


def validate_key_id(raw: str) -> str:
    """Validate an API `key_id` identifier."""
    cleaned = (raw or "").strip()
    if not cleaned or not SAFE_KEY_ID.fullmatch(cleaned):
        raise ValueError("key_id must match ^[a-z0-9][a-z0-9_-]{3,62}$")
    return cleaned


def validate_plan_tier(raw: str) -> PlanTier:
    """Validate that a plan name is one of 'free', 'pro', or 'studio'."""
    cleaned = (raw or "").strip().lower()
    if cleaned not in VALID_PLANS:
        raise ValueError("plan must be one of 'free', 'pro', or 'studio'")
    return cleaned  # type: ignore[return-value]


def generate_tenant_id(name: str) -> str:
    """Generate a URL-safe workspace identifier derived from `name` plus cryptographic entropy."""
    slug = _SLUG_NON_ALNUM_RE.sub("-", (name or "").strip().lower()).strip("-")[:32]
    if not slug or not slug[0].isalnum():
        slug = "ws"
    candidate = f"{slug}-{secrets.token_hex(4)}"
    return validate_tenant_id(candidate[:63])


def hash_api_key(plaintext: str) -> str:
    """Return lowercase hex SHA-256 digest of a `cb_` API key."""
    return hashlib.sha256((plaintext or "").encode("utf-8")).hexdigest()


def verify_key_digest(presented_key: str, expected_sha256: str) -> bool:
    """Constant-time comparison between a presented `cb_` key and a stored SHA-256 hex digest."""
    if not presented_key or not expected_sha256:
        return False
    actual = hash_api_key(presented_key)
    return hmac.compare_digest(actual.lower(), expected_sha256.lower())


def generate_api_key() -> tuple[str, str, str, str]:
    """Generate `(key_id, plaintext_cb_key, display_prefix, key_sha256)`."""
    key_id = f"key_{secrets.token_hex(8)}"
    secret_part = secrets.token_urlsafe(32)
    plaintext = f"{API_KEY_PREFIX}{secret_part}"
    prefix = plaintext[:12]
    key_sha256 = hash_api_key(plaintext)
    return key_id, plaintext, prefix, key_sha256


@dataclass(frozen=True)
class AuthPrincipal:
    """Authenticated caller identity resolved from admin token, loopback, or scoped `cb_` key."""

    tenant_id: str = DEFAULT_TENANT_ID
    is_admin: bool = True
    key_id: str | None = None


@dataclass
class TenantRecord:
    """Durable multi-tenant workspace with plan tier, Stripe IDs, and monthly clip usage."""

    tenant_id: str
    name: str
    plan: PlanTier = "free"
    stripe_customer_id: str | None = None
    stripe_subscription_id: str | None = None
    monthly_clip_seconds_used: int = 0
    created_at: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class TenantApiKeyRecord:
    """Metadata for a scoped `cb_` API key (never exposes plaintext or SHA-256 hash)."""

    key_id: str
    tenant_id: str
    prefix: str
    label: str
    revoked_at: str | None = None
    created_at: str = ""

    def as_dict(self) -> dict:
        return asdict(self)
