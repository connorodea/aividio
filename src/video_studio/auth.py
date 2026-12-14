"""Self-serve auth primitives: scrypt password hashing, sessions, verification/reset tokens, and email delivery."""

import base64
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from datetime import timedelta

import httpx
from fastapi import HTTPException, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import (
    TEAM_ROLES,
    ApiKey,
    AuthToken,
    Tenant,
    User,
    UserSession,
    WorkspaceMembership,
    hash_key,
    utcnow,
)

log = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "vs_session"
# Non-verifiable sentinel for passwordless accounts (verify_password requires scheme == "scrypt").
PASSWORDLESS_HASH_SENTINEL = "!passwordless"
# OWASP scrypt guidance: N=2^17 (131072), r=8, p=1 (~128 MiB RAM).
_SCRYPT_N = 1 << 17
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 256 * 1024 * 1024
_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_RESEND_URL = "https://api.resend.com/emails"


def normalize_email(raw: str) -> str:
    email = raw.strip().lower()
    if not email or len(email) > 320 or not _EMAIL_RE.match(email):
        raise ValueError("invalid email address")
    return email


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """Hash a password with stdlib scrypt (memory-hard KDF, RFC 7914)."""
    if len(password) < 8 or len(password) > 128:
        raise ValueError("password must be between 8 and 128 characters")
    raw_salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=raw_salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    s_b64 = base64.urlsafe_b64encode(raw_salt).decode("ascii")
    d_b64 = base64.urlsafe_b64encode(digest).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${s_b64}${d_b64}"


_DUMMY_HASH = hash_password("dummy-password-for-timing-equalization", salt=b"0123456789abcdef")


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    target = stored_hash or _DUMMY_HASH
    try:
        scheme, n_s, r_s, p_s, s_b64, d_b64 = target.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        if n < 1024 or n > (1 << 20) or r < 1 or r > 64 or p < 1 or p > 16 or (128 * n * r * p) > _SCRYPT_MAXMEM:
            return False
        salt = base64.urlsafe_b64decode(s_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(d_b64.encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    matched = hmac.compare_digest(derived, expected)
    return matched if stored_hash is not None else False


def create_user_session(
    db: Session,
    user: User | None,
    ttl_s: int,
    *,
    tenant_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    auth_method: str = "password",
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[UserSession, str]:
    resolved_tenant_id = tenant_id or (user.tenant_id if user is not None else None)
    if resolved_tenant_id is None:
        raise ValueError("tenant_id or user is required to create a session")
    raw = "vss_" + secrets.token_urlsafe(32)
    now = utcnow()
    sess = UserSession(
        user_id=user.id if user is not None else None,
        tenant_id=resolved_tenant_id,
        api_key_id=api_key_id,
        auth_method=auth_method,
        user_agent=(user_agent or "")[:255] or None,
        ip_address=(ip_address or "")[:64] or None,
        token_hash=hash_key(raw),
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(seconds=ttl_s),
    )
    db.add(sess)
    db.flush()
    return sess, raw


def resolve_session_role(db: Session, sess: UserSession) -> str | None:
    """Resolve the active workspace role for a server-side session, or None if access was revoked."""
    if sess.api_key_id is not None:
        key = db.get(ApiKey, sess.api_key_id)
        if key is None or key.revoked_at is not None or key.tenant_id != sess.tenant_id:
            return None
        role = key.role if key.role in TEAM_ROLES else "owner"
        if sess.user_id is None:
            return role
    if sess.user_id is not None:
        membership = db.execute(
            select(WorkspaceMembership).where(
                WorkspaceMembership.tenant_id == sess.tenant_id,
                WorkspaceMembership.user_id == sess.user_id,
            )
        ).scalar_one_or_none()
        if membership is not None:
            return membership.role if membership.role in TEAM_ROLES else "viewer"
        # Backward compatibility for pre-membership users whose primary tenant matches the session.
        user = db.get(User, sess.user_id)
        if user is None:
            return None
        has_any_membership = (
            db.execute(
                select(WorkspaceMembership.id).where(WorkspaceMembership.user_id == sess.user_id).limit(1)
            ).scalar_one_or_none()
            is not None
        )
        if not has_any_membership and user.tenant_id == sess.tenant_id:
            return user.role if user.role in TEAM_ROLES else "owner"
        return None
    return None


def lookup_active_session(db: Session, raw_token: str) -> UserSession | None:
    if not raw_token:
        return None
    sess = db.execute(
        select(UserSession).where(
            UserSession.token_hash == hash_key(raw_token),
            UserSession.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if sess is None:
        return None
    expires = sess.expires_at
    now = utcnow()
    if expires.tzinfo is None:
        now = now.replace(tzinfo=None)
    if expires <= now:
        return None
    if resolve_session_role(db, sess) is None:
        return None
    return sess


def revoke_user_session(db: Session, raw_token: str) -> bool:
    if not raw_token:
        return False
    sess = db.execute(
        select(UserSession).where(
            UserSession.token_hash == hash_key(raw_token),
            UserSession.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if sess is None:
        return False
    sess.revoked_at = utcnow()
    db.flush()
    return True


def revoke_all_user_sessions(db: Session, user_id: uuid.UUID) -> int:
    result = db.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    db.flush()
    return int(result.rowcount or 0)


def create_auth_token(db: Session, user_id: uuid.UUID, purpose: str, ttl_s: int) -> tuple[AuthToken, str]:
    raw = secrets.token_urlsafe(32)
    now = utcnow()
    tok = AuthToken(
        user_id=user_id,
        purpose=purpose,
        token_hash=hash_key(raw),
        created_at=now,
        expires_at=now + timedelta(seconds=ttl_s),
    )
    db.add(tok)
    db.flush()
    return tok, raw


def consume_auth_token(db: Session, raw_token: str, purpose: str) -> AuthToken | None:
    """Atomically consume a single-use, unexpired auth token so at most one concurrent caller succeeds."""
    if not raw_token:
        return None
    now = utcnow()
    cmp_now = now.replace(tzinfo=None) if db.bind is not None and db.bind.dialect.name == "sqlite" else now
    token_id = db.execute(
        update(AuthToken)
        .where(
            AuthToken.token_hash == hash_key(raw_token),
            AuthToken.purpose == purpose,
            AuthToken.consumed_at.is_(None),
            AuthToken.expires_at > cmp_now,
        )
        .values(consumed_at=now)
        .returning(AuthToken.id)
    ).scalar_one_or_none()
    if token_id is None:
        return None
    return db.get(AuthToken, token_id)


def verify_cookie_csrf(request: Request, settings: Settings) -> None:
    """Block cross-site unsafe requests authenticated via the browser session cookie."""
    if request.method.upper() in _SAFE_HTTP_METHODS:
        return
    expected_origin = settings.web_origin.rstrip("/")
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if origin:
        if origin != expected_origin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-site request blocked")
        if sec_fetch_site and sec_fetch_site != "same-origin":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-site request blocked")
        return
    if sec_fetch_site == "same-origin":
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, "missing same-origin header for cookie-authenticated request")


def set_session_cookie(response: Response, raw_token: str, settings: Settings) -> None:
    secure = settings.vs_env == "production" or settings.web_origin.startswith("https://")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=settings.auth_session_ttl_s,
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    secure = settings.vs_env == "production" or settings.web_origin.startswith("https://")
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure,
    )


def deliver_auth_email(
    settings: Settings,
    *,
    kind: str,
    to_email: str,
    link: str,
    user_id: str | uuid.UUID | None = None,
) -> str:
    """Send transactional auth email via Resend when configured. Never logs tokens, links, or email PII."""
    uid = str(user_id) if user_id is not None else "unknown"
    if settings.resend_api_key.strip() and settings.auth_email_from.strip():
        if kind == "verify_email":
            subject = "Verify your Video Studio email"
            body_text = f"Verify your email by opening this link:\n\n{link}\n"
        elif kind == "existing_account":
            subject = "Sign in to your Video Studio account"
            body_text = (
                "Someone tried to create a Video Studio account with this email address. "
                f"You already have an account — sign in or reset your password here:\n\n{link}\n"
            )
        elif kind == "team_invite":
            subject = "You have been invited to a Video Studio workspace"
            body_text = (
                "You were invited to join a Video Studio team workspace. "
                f"Accept your invitation using this link:\n\n{link}\n"
            )
        elif kind == "magic_login":
            subject = "Your AIVIDIO sign-in link"
            body_text = (
                "Sign in to your AIVIDIO workspace with one click — no password needed:\n\n"
                f"{link}\n\n"
                "This single-use link expires shortly. If you did not request it, you can ignore this email.\n"
            )
        else:
            subject = "Reset your Video Studio password"
            body_text = f"Reset your password by opening this link:\n\n{link}\n"
        try:
            resp = httpx.post(
                _RESEND_URL,
                headers={"Authorization": f"Bearer {settings.resend_api_key.strip()}"},
                json={
                    "from": settings.auth_email_from.strip(),
                    "to": [to_email],
                    "subject": subject,
                    "text": body_text,
                },
                timeout=5.0,
            )
            if 200 <= resp.status_code < 300:
                log.info("auth.%s delivery=resend user=%s", kind, uid)
                return "resend"
            log.warning("auth.%s delivery=failed status=%s user=%s", kind, resp.status_code, uid)
            return "failed"
        except httpx.HTTPError as exc:
            log.warning("auth.%s delivery=error err=%s user=%s", kind, type(exc).__name__, uid)
            return "failed"
    log.info("auth.%s delivery=suppressed user=%s", kind, uid)
    return "suppressed"


def provision_polar_account(
    db: Session,
    *,
    email: str | None,
    name: str | None,
    plan: str | None,
    polar_customer_id: str | None,
    polar_subscription_id: str | None = None,
    tenant_id_hint: str | None = None,
    activate: bool = True,
) -> tuple[Tenant, User | None]:
    """Idempotently locate or provision a Tenant + passwordless owner User from a verified Polar event/checkout.

    Raises `LookupError` when `tenant_id_hint` does not exist or conflicts with another tenant's Polar customer.
    """
    from video_studio.team import ensure_membership

    norm_email: str | None = None
    if email:
        try:
            norm_email = normalize_email(email)
        except ValueError:
            norm_email = None

    resolved_plan = plan if plan in ("creator", "pro", "business", "self_hosted") else "pro"
    tenant: Tenant | None = None
    user: User | None = None

    if tenant_id_hint:
        try:
            tid = uuid.UUID(tenant_id_hint)
        except ValueError as exc:
            raise LookupError("tenant not found") from exc
        tenant = db.execute(select(Tenant).where(Tenant.id == tid).with_for_update()).scalar_one_or_none()
        if tenant is None:
            raise LookupError("tenant not found")
        if polar_customer_id and tenant.polar_customer_id and tenant.polar_customer_id != polar_customer_id:
            raise LookupError("tenant bound to another polar customer")
        if polar_customer_id:
            other = db.execute(select(Tenant).where(Tenant.polar_customer_id == polar_customer_id)).scalar_one_or_none()
            if other is not None and other.id != tenant.id:
                raise LookupError("polar customer bound to another tenant")
    else:
        if polar_customer_id:
            tenant = db.execute(
                select(Tenant).where(Tenant.polar_customer_id == polar_customer_id).with_for_update()
            ).scalar_one_or_none()
        if tenant is None and norm_email:
            existing_user = db.execute(select(User).where(User.email == norm_email)).scalar_one_or_none()
            if existing_user is not None:
                user = existing_user
                tenant = db.execute(
                    select(Tenant).where(Tenant.id == existing_user.tenant_id).with_for_update()
                ).scalar_one_or_none()
                if (
                    tenant is not None
                    and polar_customer_id
                    and tenant.polar_customer_id
                    and tenant.polar_customer_id != polar_customer_id
                ):
                    raise LookupError("tenant bound to another polar customer")

    if tenant is None:
        workspace_name = (
            (name or "").strip()[:200]
            or (norm_email.split("@", 1)[0][:200] if norm_email else "")
            or "AIVIDIO Workspace"
        )
        tenant = Tenant(
            name=workspace_name,
            plan=resolved_plan,
            billing_status="active" if activate else "pending_payment",
            polar_customer_id=polar_customer_id,
            polar_subscription_id=polar_subscription_id,
        )
        db.add(tenant)
        db.flush()
    else:
        if polar_customer_id and not tenant.polar_customer_id:
            tenant.polar_customer_id = polar_customer_id
        if polar_subscription_id:
            tenant.polar_subscription_id = polar_subscription_id
        if activate:
            tenant.billing_status = "active"
            tenant.plan = resolved_plan

    if user is None and norm_email:
        candidate = db.execute(select(User).where(User.email == norm_email)).scalar_one_or_none()
        if candidate is not None and candidate.tenant_id == tenant.id:
            user = candidate
        elif candidate is None:
            user = User(
                tenant_id=tenant.id,
                email=norm_email,
                display_name=(name or "").strip()[:200] or None,
                role="owner",
                password_hash=PASSWORDLESS_HASH_SENTINEL,
                email_verified_at=utcnow(),
            )
            db.add(user)
            db.flush()
            ensure_membership(db, tenant.id, user, role="owner")

    if user is None:
        user = db.execute(select(User).where(User.tenant_id == tenant.id).limit(1)).scalar_one_or_none()
    elif user.email_verified_at is None:
        user.email_verified_at = utcnow()

    return tenant, user
