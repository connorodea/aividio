"""Business-plan OIDC SSO: discovery, PKCE S256, JWKS RS*/ES* ID-token verification, and user provisioning."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from video_studio import tenant_secrets
from video_studio.auth import normalize_email
from video_studio.config import Settings
from video_studio.db import (
    TEAM_ROLES,
    OidcAuthState,
    OidcProvider,
    Tenant,
    User,
    UserOidcIdentity,
    WorkspaceMembership,
    hash_key,
    utcnow,
)
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.team import TeamError, ensure_membership, normalize_role

log = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_OIDC_STATE_TTL_S = 600
_CLOCK_SKEW_S = 60

_RSA_ALGS: dict[str, type[hashes.HashAlgorithm]] = {
    "RS256": hashes.SHA256,
    "RS384": hashes.SHA384,
    "RS512": hashes.SHA512,
}
_EC_ALGS: dict[str, tuple[type[hashes.HashAlgorithm], type[ec.EllipticCurve], int]] = {
    "ES256": (hashes.SHA256, ec.SECP256R1, 32),
    "ES384": (hashes.SHA384, ec.SECP384R1, 48),
    "ES512": (hashes.SHA512, ec.SECP521R1, 66),
}
_EC_CURVES: dict[str, type[ec.EllipticCurve]] = {
    "P-256": ec.SECP256R1,
    "P-384": ec.SECP384R1,
    "P-521": ec.SECP521R1,
}


def _http_client() -> httpx.Client:
    """HTTP client for OIDC IdP calls. Redirects stay off so every URL passes netguard."""
    return httpx.Client(timeout=10.0, follow_redirects=False)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def validate_slug(raw: str) -> str:
    slug = raw.strip().lower()
    if not _SLUG_RE.match(slug):
        raise TeamError(422, "slug must be 3-64 lowercase letters, digits, or hyphens (no leading/trailing hyphen)")
    return slug


def validate_domains(domains: list[str] | None) -> list[str]:
    if not domains:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in domains:
        d = raw.strip().lower().lstrip("@")
        if not d or len(d) > 253 or not _DOMAIN_RE.match(d):
            raise TeamError(422, f"invalid allowed domain {raw!r}")
        if d not in seen:
            seen.add(d)
            out.append(d)
    if len(out) > 50:
        raise TeamError(422, "at most 50 allowed domains per OIDC provider")
    return out


def validate_https_endpoint(url: str, label: str) -> str:
    cleaned = url.strip().rstrip("/")
    try:
        netguard.require_public_https(cleaned)
    except ProviderError as exc:
        raise TeamError(422, f"invalid {label}: {exc}") from exc
    return cleaned


def validate_return_to(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    path = raw.strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path or "\n" in path or "\r" in path:
        raise TeamError(422, "return_to must be a relative path starting with '/'")
    if len(path) > 512:
        raise TeamError(422, "return_to must be at most 512 characters")
    return path


def require_business_plan(tenant: Tenant) -> None:
    if tenant.plan != "business":
        raise TeamError(403, "OIDC SSO requires the business plan")


def callback_url_for(settings: Settings, slug: str) -> str:
    return f"{settings.web_origin.rstrip('/')}/auth/oidc/{slug}/callback"


def upsert_oidc_provider(
    db: Session,
    tenant: Tenant,
    settings: Settings,
    *,
    slug: str,
    issuer: str,
    client_id: str,
    client_secret: str | None = None,
    authorization_endpoint: str | None = None,
    token_endpoint: str | None = None,
    jwks_uri: str | None = None,
    userinfo_endpoint: str | None = None,
    scopes: str = "openid email profile",
    allowed_domains: list[str] | None = None,
    default_role: str = "viewer",
    auto_provision: bool = True,
    enabled: bool = True,
) -> OidcProvider:
    require_business_plan(tenant)
    clean_slug = validate_slug(slug)
    clean_issuer = validate_https_endpoint(issuer, "issuer")
    clean_client_id = client_id.strip()
    if not clean_client_id or len(clean_client_id) > 255:
        raise TeamError(422, "client_id must be 1-255 characters")
    clean_role = normalize_role(default_role)
    clean_domains = validate_domains(allowed_domains)
    clean_scopes = " ".join(scopes.split()) or "openid email profile"
    if "openid" not in clean_scopes.split():
        raise TeamError(422, "scopes must include 'openid'")

    clean_auth_ep = (
        validate_https_endpoint(authorization_endpoint, "authorization_endpoint") if authorization_endpoint else None
    )
    clean_token_ep = validate_https_endpoint(token_endpoint, "token_endpoint") if token_endpoint else None
    clean_jwks = validate_https_endpoint(jwks_uri, "jwks_uri") if jwks_uri else None
    clean_userinfo = validate_https_endpoint(userinfo_endpoint, "userinfo_endpoint") if userinfo_endpoint else None

    conflict = db.execute(
        select(OidcProvider.id).where(OidcProvider.slug == clean_slug, OidcProvider.tenant_id != tenant.id)
    ).scalar_one_or_none()
    if conflict is not None:
        raise TeamError(409, "that SSO slug is already in use")

    sealed_secret: str | None = None
    if client_secret is not None:
        stripped = client_secret.strip()
        if stripped:
            try:
                sealed_secret = tenant_secrets.seal(settings.signing_secret, tenant.id, stripped)
            except tenant_secrets.SecretError as exc:
                raise TeamError(503, str(exc)) from exc

    existing = db.execute(select(OidcProvider).where(OidcProvider.tenant_id == tenant.id)).scalar_one_or_none()
    now = utcnow()
    if existing is None:
        provider = OidcProvider(
            tenant_id=tenant.id,
            slug=clean_slug,
            issuer=clean_issuer,
            client_id=clean_client_id,
            client_secret_sealed=sealed_secret,
            authorization_endpoint=clean_auth_ep,
            token_endpoint=clean_token_ep,
            jwks_uri=clean_jwks,
            userinfo_endpoint=clean_userinfo,
            scopes=clean_scopes,
            allowed_domains=clean_domains,
            default_role=clean_role,
            auto_provision=auto_provision,
            enabled=enabled,
            created_at=now,
            updated_at=now,
        )
        db.add(provider)
        db.flush()
        return provider

    existing.slug = clean_slug
    existing.issuer = clean_issuer
    existing.client_id = clean_client_id
    if client_secret is not None:
        existing.client_secret_sealed = sealed_secret
    existing.authorization_endpoint = clean_auth_ep
    existing.token_endpoint = clean_token_ep
    existing.jwks_uri = clean_jwks
    existing.userinfo_endpoint = clean_userinfo
    existing.scopes = clean_scopes
    existing.allowed_domains = clean_domains
    existing.default_role = clean_role
    existing.auto_provision = auto_provision
    existing.enabled = enabled
    existing.updated_at = now
    db.flush()
    return existing


def resolve_oidc_endpoints(provider: OidcProvider) -> dict[str, str]:
    """Return validated authorization, token, jwks, and optional userinfo endpoints via config or discovery."""
    if provider.authorization_endpoint and provider.token_endpoint and provider.jwks_uri:
        endpoints = {
            "authorization_endpoint": validate_https_endpoint(
                provider.authorization_endpoint, "authorization_endpoint"
            ),
            "token_endpoint": validate_https_endpoint(provider.token_endpoint, "token_endpoint"),
            "jwks_uri": validate_https_endpoint(provider.jwks_uri, "jwks_uri"),
        }
        if provider.userinfo_endpoint:
            endpoints["userinfo_endpoint"] = validate_https_endpoint(provider.userinfo_endpoint, "userinfo_endpoint")
        return endpoints

    discovery_url = f"{provider.issuer.rstrip('/')}/.well-known/openid-configuration"
    validate_https_endpoint(discovery_url, "discovery URL")
    try:
        with _http_client() as client:
            resp = client.get(discovery_url)
    except httpx.HTTPError as exc:
        log.warning("oidc.discovery_error tenant=%s err=%s", provider.tenant_id, type(exc).__name__)
        raise TeamError(502, "failed to fetch OIDC discovery document") from exc
    if resp.status_code != 200:
        raise TeamError(502, f"OIDC discovery returned HTTP {resp.status_code}")
    try:
        doc = resp.json()
    except ValueError as exc:
        raise TeamError(502, "OIDC discovery document was not valid JSON") from exc
    if not isinstance(doc, dict):
        raise TeamError(502, "OIDC discovery document must be a JSON object")
    if (doc.get("issuer") or "").rstrip("/") != provider.issuer.rstrip("/"):
        raise TeamError(502, "OIDC discovery issuer mismatch")

    auth_ep = provider.authorization_endpoint or doc.get("authorization_endpoint")
    token_ep = provider.token_endpoint or doc.get("token_endpoint")
    jwks_uri = provider.jwks_uri or doc.get("jwks_uri")
    userinfo_ep = provider.userinfo_endpoint or doc.get("userinfo_endpoint")
    if not auth_ep or not token_ep or not jwks_uri:
        raise TeamError(502, "OIDC discovery document missing required endpoints")

    endpoints = {
        "authorization_endpoint": validate_https_endpoint(str(auth_ep), "authorization_endpoint"),
        "token_endpoint": validate_https_endpoint(str(token_ep), "token_endpoint"),
        "jwks_uri": validate_https_endpoint(str(jwks_uri), "jwks_uri"),
    }
    if userinfo_ep:
        endpoints["userinfo_endpoint"] = validate_https_endpoint(str(userinfo_ep), "userinfo_endpoint")
    return endpoints


def start_oidc_login(
    db: Session,
    slug: str,
    settings: Settings,
    *,
    return_to: str | None = None,
    redirect_uri: str | None = None,
) -> dict:
    clean_slug = slug.strip().lower()
    provider = db.execute(select(OidcProvider).where(OidcProvider.slug == clean_slug)).scalar_one_or_none()
    if provider is None or not provider.enabled:
        raise TeamError(404, "OIDC provider not found")
    tenant = db.get(Tenant, provider.tenant_id)
    if tenant is None:
        raise TeamError(404, "OIDC provider not found")
    require_business_plan(tenant)
    if tenant.billing_status != "active":
        raise TeamError(402, f"an active business subscription is required (status: {tenant.billing_status})")

    clean_return = validate_return_to(return_to)
    resolved_redirect = (
        validate_https_endpoint(redirect_uri, "redirect_uri")
        if redirect_uri
        else callback_url_for(settings, provider.slug)
    )
    endpoints = resolve_oidc_endpoints(provider)

    raw_state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = _b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
    now = utcnow()
    expires_at = now + timedelta(seconds=_OIDC_STATE_TTL_S)

    state_row = OidcAuthState(
        tenant_id=tenant.id,
        state_hash=hash_key(raw_state),
        nonce=nonce,
        code_verifier=code_verifier,
        redirect_uri=resolved_redirect,
        return_to=clean_return,
        created_at=now,
        expires_at=expires_at,
    )
    db.add(state_row)
    db.flush()

    params = urlencode(
        {
            "response_type": "code",
            "client_id": provider.client_id,
            "redirect_uri": resolved_redirect,
            "scope": provider.scopes,
            "state": raw_state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    sep = "&" if "?" in endpoints["authorization_endpoint"] else "?"
    return {
        "authorization_url": f"{endpoints['authorization_endpoint']}{sep}{params}",
        "state": raw_state,
        "expires_at": expires_at,
        "tenant_id": str(tenant.id),
        "slug": provider.slug,
    }


def consume_oidc_state(db: Session, tenant_id: uuid.UUID, raw_state: str) -> OidcAuthState | None:
    if not raw_state:
        return None
    now = utcnow()
    cmp_now = now.replace(tzinfo=None) if db.bind is not None and db.bind.dialect.name == "sqlite" else now
    state_id = db.execute(
        update(OidcAuthState)
        .where(
            OidcAuthState.tenant_id == tenant_id,
            OidcAuthState.state_hash == hash_key(raw_state),
            OidcAuthState.consumed_at.is_(None),
            OidcAuthState.expires_at > cmp_now,
        )
        .values(consumed_at=now)
        .returning(OidcAuthState.id)
    ).scalar_one_or_none()
    if state_id is None:
        return None
    return db.get(OidcAuthState, state_id)


def _jwk_to_public_key(jwk: dict, alg: str):
    kty = jwk.get("kty")
    if alg in _RSA_ALGS:
        if kty != "RSA":
            raise TeamError(401, "JWKS key type mismatch for RSA token")
        n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
        e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
        return rsa.RSAPublicNumbers(e, n).public_key()
    if alg in _EC_ALGS:
        if kty != "EC":
            raise TeamError(401, "JWKS key type mismatch for EC token")
        crv_name = jwk.get("crv")
        curve_cls = _EC_CURVES.get(crv_name)
        _, expected_curve, coord_len = _EC_ALGS[alg]
        if curve_cls is not expected_curve:
            raise TeamError(401, "JWKS curve mismatch for EC token")
        x_bytes = _b64url_decode(jwk["x"])
        y_bytes = _b64url_decode(jwk["y"])
        if len(x_bytes) > coord_len or len(y_bytes) > coord_len:
            raise TeamError(401, "invalid EC JWK coordinates")
        return ec.EllipticCurvePublicNumbers(
            int.from_bytes(x_bytes, "big"),
            int.from_bytes(y_bytes, "big"),
            expected_curve(),
        ).public_key()
    raise TeamError(401, f"unsupported OIDC ID token algorithm {alg!r}")


def verify_id_token(
    id_token: str,
    *,
    jwks: dict,
    issuer: str,
    client_id: str,
    expected_nonce: str,
    now: float | None = None,
) -> dict:
    """Cryptographically verify an OIDC ID token (RS256/384/512 or ES256/384/512) and validate standard claims."""
    parts = id_token.split(".")
    if len(parts) != 3:
        raise TeamError(401, "malformed OIDC ID token")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(sig_b64)
    except (ValueError, TypeError) as exc:
        raise TeamError(401, "malformed OIDC ID token encoding") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TeamError(401, "malformed OIDC ID token structure")

    alg = header.get("alg")
    if alg not in _RSA_ALGS and alg not in _EC_ALGS:
        raise TeamError(401, f"unsupported OIDC ID token algorithm {alg!r}")

    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys:
        raise TeamError(401, "OIDC JWKS contains no keys")
    kid = header.get("kid")
    candidates = [k for k in keys if isinstance(k, dict) and (not k.get("use") or k.get("use") == "sig")]
    if kid:
        candidates = [k for k in candidates if k.get("kid") == kid]
    if not candidates:
        raise TeamError(401, "no matching signing key in OIDC JWKS")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    verified = False
    for jwk in candidates:
        try:
            pub = _jwk_to_public_key(jwk, alg)
            if alg in _RSA_ALGS:
                pub.verify(signature, signing_input, padding.PKCS1v15(), _RSA_ALGS[alg]())
            else:
                hash_cls, _, coord_len = _EC_ALGS[alg]
                if len(signature) != coord_len * 2:
                    continue
                r_int = int.from_bytes(signature[:coord_len], "big")
                s_int = int.from_bytes(signature[coord_len:], "big")
                der_sig = encode_dss_signature(r_int, s_int)
                pub.verify(der_sig, signing_input, ec.ECDSA(hash_cls()))
            verified = True
            break
        except (InvalidSignature, KeyError, ValueError, TypeError, TeamError):
            continue
    if not verified:
        raise TeamError(401, "OIDC ID token signature verification failed")

    ts = now if now is not None else time.time()
    token_iss = str(claims.get("iss") or "").rstrip("/")
    if token_iss != issuer.rstrip("/"):
        raise TeamError(401, "OIDC ID token issuer mismatch")

    aud = claims.get("aud")
    if isinstance(aud, str):
        aud_list = [aud]
    elif isinstance(aud, list):
        aud_list = [str(a) for a in aud]
    else:
        aud_list = []
    if client_id not in aud_list:
        raise TeamError(401, "OIDC ID token audience mismatch")
    if len(aud_list) > 1 and claims.get("azp") != client_id:
        raise TeamError(401, "OIDC ID token authorized party (azp) mismatch")

    exp = claims.get("exp")
    if not isinstance(exp, int | float) or exp <= ts - _CLOCK_SKEW_S:
        raise TeamError(401, "OIDC ID token is expired")
    nbf = claims.get("nbf")
    if nbf is not None and (not isinstance(nbf, int | float) or nbf > ts + _CLOCK_SKEW_S):
        raise TeamError(401, "OIDC ID token is not yet valid")

    if claims.get("nonce") != expected_nonce:
        raise TeamError(401, "OIDC ID token nonce mismatch")

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise TeamError(401, "OIDC ID token missing subject")

    return claims


def complete_oidc_callback(
    db: Session,
    slug: str,
    settings: Settings,
    *,
    code: str,
    state: str,
) -> tuple[Tenant, User, str, str | None]:
    """Exchange OIDC code, verify ID token via JWKS, enforce allowed domains, and resolve/provision user."""
    clean_slug = slug.strip().lower()
    provider = db.execute(select(OidcProvider).where(OidcProvider.slug == clean_slug)).scalar_one_or_none()
    if provider is None or not provider.enabled:
        raise TeamError(404, "OIDC provider not found")
    tenant = db.get(Tenant, provider.tenant_id)
    if tenant is None:
        raise TeamError(404, "OIDC provider not found")
    require_business_plan(tenant)
    if tenant.billing_status != "active":
        raise TeamError(402, f"an active business subscription is required (status: {tenant.billing_status})")

    state_row = consume_oidc_state(db, tenant.id, state)
    if state_row is None:
        raise TeamError(400, "invalid or expired OIDC state")

    endpoints = resolve_oidc_endpoints(provider)
    token_data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": state_row.redirect_uri,
        "client_id": provider.client_id,
        "code_verifier": state_row.code_verifier,
    }
    if provider.client_secret_sealed:
        try:
            token_data["client_secret"] = tenant_secrets.open_(
                settings.signing_secret, tenant.id, provider.client_secret_sealed
            )
        except tenant_secrets.SecretError as exc:
            raise TeamError(503, str(exc)) from exc

    try:
        with _http_client() as client:
            token_resp = client.post(endpoints["token_endpoint"], data=token_data)
            if token_resp.status_code != 200:
                raise TeamError(401, f"OIDC token exchange failed (HTTP {token_resp.status_code})")
            token_payload = token_resp.json()
            jwks_resp = client.get(endpoints["jwks_uri"])
            if jwks_resp.status_code != 200:
                raise TeamError(502, f"OIDC JWKS fetch failed (HTTP {jwks_resp.status_code})")
            jwks = jwks_resp.json()
    except httpx.HTTPError as exc:
        log.warning("oidc.exchange_error tenant=%s err=%s", tenant.id, type(exc).__name__)
        raise TeamError(502, "failed to reach OIDC identity provider") from exc
    except ValueError as exc:
        raise TeamError(502, "OIDC identity provider returned invalid JSON") from exc

    id_token = token_payload.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise TeamError(401, "OIDC token response missing id_token")

    claims = verify_id_token(
        id_token,
        jwks=jwks,
        issuer=provider.issuer,
        client_id=provider.client_id,
        expected_nonce=state_row.nonce,
    )

    email_raw = claims.get("email")
    email_verified = claims.get("email_verified")
    display_name = claims.get("name") if isinstance(claims.get("name"), str) else None

    if (
        (not email_raw or email_verified is None)
        and endpoints.get("userinfo_endpoint")
        and token_payload.get("access_token")
    ):
        try:
            with _http_client() as client:
                ui_resp = client.get(
                    endpoints["userinfo_endpoint"],
                    headers={"Authorization": f"Bearer {token_payload['access_token']}"},
                )
            if ui_resp.status_code == 200:
                ui = ui_resp.json()
                if isinstance(ui, dict) and ui.get("sub") == claims["sub"]:
                    email_raw = email_raw or ui.get("email")
                    if email_verified is None:
                        email_verified = ui.get("email_verified")
                    display_name = display_name or (ui.get("name") if isinstance(ui.get("name"), str) else None)
        except (httpx.HTTPError, ValueError):
            pass

    if not isinstance(email_raw, str) or not email_raw.strip():
        raise TeamError(401, "OIDC identity did not provide an email address")
    if email_verified is False:
        raise TeamError(403, "OIDC email address is not verified by the identity provider")
    try:
        email = normalize_email(email_raw)
    except ValueError as exc:
        raise TeamError(401, str(exc)) from exc

    allowed = [d.lower() for d in (provider.allowed_domains or [])]
    if allowed:
        domain = email.rsplit("@", 1)[1].lower()
        if domain not in allowed:
            raise TeamError(403, "email domain is not permitted for this workspace's OIDC provider")

    subject = claims["sub"].strip()
    now = utcnow()
    identity = db.execute(
        select(UserOidcIdentity).where(
            UserOidcIdentity.tenant_id == tenant.id,
            UserOidcIdentity.issuer == provider.issuer,
            UserOidcIdentity.subject == subject,
        )
    ).scalar_one_or_none()

    user: User | None = db.get(User, identity.user_id) if identity is not None else None
    if user is None:
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()

    if user is None:
        if not provider.auto_provision:
            raise TeamError(403, "account is not provisioned in this workspace")
        default_role = provider.default_role if provider.default_role in TEAM_ROLES else "viewer"
        user = User(
            tenant_id=tenant.id,
            email=email,
            display_name=(display_name or "").strip()[:200] or None,
            role=default_role,
            # Unusable password hash ("!" prefix fails verify_password in constant time) for SSO-only accounts.
            password_hash="!" + secrets.token_hex(32),
            email_verified_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        db.flush()
        membership = ensure_membership(db, tenant.id, user, role=default_role)
    else:
        membership = db.execute(
            select(WorkspaceMembership).where(
                WorkspaceMembership.tenant_id == tenant.id,
                WorkspaceMembership.user_id == user.id,
            )
        ).scalar_one_or_none()
        if membership is None:
            if not provider.auto_provision:
                raise TeamError(403, "user is not a member of this workspace")
            default_role = provider.default_role if provider.default_role in TEAM_ROLES else "viewer"
            membership = ensure_membership(db, tenant.id, user, role=default_role)
        if user.email_verified_at is None:
            user.email_verified_at = now
        if display_name and not user.display_name:
            user.display_name = display_name.strip()[:200] or None

    if identity is None:
        identity = UserOidcIdentity(
            tenant_id=tenant.id,
            user_id=user.id,
            issuer=provider.issuer,
            subject=subject,
            email=email,
            created_at=now,
            last_login_at=now,
        )
        db.add(identity)
    else:
        identity.email = email
        identity.last_login_at = now
    db.flush()

    return tenant, user, membership.role, state_row.return_to
