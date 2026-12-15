"""Self-serve authentication routes (/v1/auth/*): signup, login, logout, email verification, password reset, me."""

import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from video_studio.api import MAX_ACTIVE_KEYS, DbSession, TenantId, _active_keys, _limiter, _lock_tenant
from video_studio.auth import (
    SESSION_COOKIE_NAME,
    clear_session_cookie,
    consume_auth_token,
    create_auth_token,
    create_user_session,
    deliver_auth_email,
    hash_password,
    lookup_active_session,
    normalize_email,
    provision_polar_account,
    revoke_all_user_sessions,
    revoke_user_session,
    set_session_cookie,
    verify_cookie_csrf,
    verify_password,
)
from video_studio.config import get_settings
from video_studio.db import Tenant, User, WorkspaceMembership, create_api_key, hash_key, utcnow
from video_studio.observability import audit
from video_studio.ratelimit import AUTH_LIMITS
from video_studio.team import ensure_membership, resolve_user_role

router = APIRouter()

_TRUSTED_PROXIES = frozenset({"127.0.0.1", "::1", "localhost"})


def _client_ip(request: Request) -> str:
    peer = (request.client.host if request.client else "").strip() or "unknown"
    if peer in _TRUSTED_PROXIES:
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
        if forwarded:
            return forwarded
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
    return peer


def _enforce_auth_rate_limit(request: Request, action: str, *, email: str | None = None) -> None:
    limiter = _limiter()
    if not limiter:
        return
    checks: list[tuple[str, str]] = [(f"auth:{action}:ip:{_client_ip(request)}", f"{action}_ip")]
    if email:
        email_bucket = f"{action}_email"
        if email_bucket in AUTH_LIMITS:
            checks.append((f"auth:{action}:email:{hash_key(email)[:24]}", email_bucket))
    for rl_key, limit_name in checks:
        limit = AUTH_LIMITS[limit_name]
        verdict = limiter.hit(rl_key, limit)
        if not verdict.allowed:
            audit("rate_limited", kind=f"auth_{limit_name}")
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "rate limit exceeded",
                headers={
                    "Retry-After": str(max(1, verdict.retry_after_s)),
                    "X-RateLimit-Remaining": str(verdict.remaining),
                    "X-RateLimit-Consumed": str(limit.capacity - verdict.remaining),
                },
            )


class SignupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=8, max_length=128)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    mint_api_key: bool = False


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)
    mint_api_key: bool = False
    tenant_id: uuid.UUID | None = None


class VerifyEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=16, max_length=256)


class PasswordResetRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)


class PasswordResetConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=16, max_length=256)
    new_password: str = Field(min_length=8, max_length=128)


class MagicLinkRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)


class MagicLinkVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=16, max_length=256)
    mint_api_key: bool = False


class WelcomeExchangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkout_id: str = Field(min_length=4, max_length=256)


def _auth_payload(
    tenant: Tenant,
    user: User | None,
    *,
    api_key: str | None = None,
    auth_method: str = "session",
    role: str | None = None,
    session_id: uuid.UUID | None = None,
) -> dict:
    settings = get_settings()
    resolved_role = role or (user.role if user is not None else "owner") or "owner"
    payload: dict = {
        "tenant_id": str(tenant.id),
        "name": tenant.name,
        "plan": tenant.plan,
        "status": tenant.billing_status,
        "billing_status": tenant.billing_status,
        "active": tenant.billing_status == "active",
        "pricing_url": f"{settings.web_origin}/pricing",
        "auth_method": auth_method,
        "role": resolved_role,
    }
    if user is not None:
        payload["user_id"] = str(user.id)
        payload["email"] = user.email
        payload["email_verified"] = user.email_verified_at is not None
    else:
        payload["user_id"] = None
        payload["email"] = None
        payload["email_verified"] = None
    if session_id is not None:
        payload["session_id"] = str(session_id)
    if api_key is not None:
        payload["api_key"] = api_key
    return payload


def _signup_generic_payload(email: str) -> dict:
    settings = get_settings()
    return {
        "ok": True,
        "email": email,
        "status": "pending_payment",
        "billing_status": "pending_payment",
        "active": False,
        "pricing_url": f"{settings.web_origin}/pricing",
        "detail": "check your email to verify your account, then sign in to continue",
    }


@router.post("/v1/auth/signup", status_code=status.HTTP_202_ACCEPTED)
def signup(body: SignupRequest, request: Request, background_tasks: BackgroundTasks, db: DbSession) -> dict:
    """Create a self-serve user and pending_payment tenant without revealing whether the email already exists."""
    try:
        email = normalize_email(body.email)
    except ValueError as exc:
        _enforce_auth_rate_limit(request, "signup")
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    _enforce_auth_rate_limit(request, "signup", email=email)
    settings = get_settings()

    existing = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if existing is not None:
        # Run scrypt at identical cost and notify the existing address in the background to prevent enumeration.
        verify_password(body.password, None)
        background_tasks.add_task(
            deliver_auth_email,
            settings,
            kind="existing_account",
            to_email=email,
            link=f"{settings.web_origin}/login",
            user_id=existing.id,
        )
        return _signup_generic_payload(email)

    workspace_name = (body.name or "").strip() or email.split("@", 1)[0][:200] or "Workspace"
    tenant = Tenant(name=workspace_name, plan="free", billing_status="pending_payment")
    db.add(tenant)
    db.flush()

    user = User(
        tenant_id=tenant.id,
        email=email,
        role="owner",
        password_hash=hash_password(body.password),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing_after_race = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if existing_after_race is not None:
            background_tasks.add_task(
                deliver_auth_email,
                settings,
                kind="existing_account",
                to_email=email,
                link=f"{settings.web_origin}/login",
                user_id=existing_after_race.id,
            )
        return _signup_generic_payload(email)

    ensure_membership(db, tenant.id, user, role="owner")
    _, verify_token = create_auth_token(db, user.id, "verify_email", settings.auth_token_ttl_s)
    db.commit()

    verify_link = f"{settings.web_origin}/verify-email?token={verify_token}"
    background_tasks.add_task(
        deliver_auth_email,
        settings,
        kind="verify_email",
        to_email=email,
        link=verify_link,
        user_id=user.id,
    )
    audit("auth.signup", tenant=str(tenant.id), user=str(user.id))
    return _signup_generic_payload(email)


@router.post("/v1/auth/verify-email")
def verify_email(body: VerifyEmailRequest, request: Request, db: DbSession) -> dict:
    """Consume an email verification token atomically and mark the user's email as verified."""
    _enforce_auth_rate_limit(request, "verify_email")
    tok = consume_auth_token(db, body.token, "verify_email")
    if tok is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired verification token")
    user = db.get(User, tok.user_id)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired verification token")
    user.email_verified_at = utcnow()
    db.commit()
    audit("auth.email_verified", tenant=str(user.tenant_id), user=str(user.id))
    return {"verified": True, "email": user.email}


@router.post("/v1/auth/login")
def login(body: LoginRequest, request: Request, response: Response, db: DbSession) -> dict:
    """Authenticate with email + password; sets an httpOnly session cookie and optionally mints a CLI API key."""
    try:
        email = normalize_email(body.email)
    except ValueError:
        _enforce_auth_rate_limit(request, "login")
        verify_password(body.password, None)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password") from None

    _enforce_auth_rate_limit(request, "login", email=email)

    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        verify_password(body.password, None)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password")
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password")

    active_tenant_id = body.tenant_id or user.tenant_id
    role = resolve_user_role(db, active_tenant_id, user.id)
    if role is None and body.tenant_id is None:
        first_mem = db.execute(
            select(WorkspaceMembership)
            .where(WorkspaceMembership.user_id == user.id)
            .order_by(WorkspaceMembership.created_at)
            .limit(1)
        ).scalar_one_or_none()
        if first_mem is not None:
            active_tenant_id = first_mem.tenant_id
            role = first_mem.role
    if role is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password")

    tenant = db.get(Tenant, active_tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password")

    settings = get_settings()
    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=tenant.id,
        auth_method="password",
        user_agent=request.headers.get("user-agent"),
        ip_address=_client_ip(request),
    )

    raw_api_key: str | None = None
    if body.mint_api_key:
        _lock_tenant(db, tenant.id)
        if _active_keys(db, tenant.id) >= MAX_ACTIVE_KEYS:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"at most {MAX_ACTIVE_KEYS} active API keys per tenant; revoke one first",
            )
        _, raw_api_key = create_api_key(db, tenant.id, role=role, user_id=user.id)

    db.commit()
    set_session_cookie(response, raw_session, settings)
    response.delete_cookie("vs_key", path="/")
    audit("auth.login", tenant=str(tenant.id), user=str(user.id), role=role, minted_key=body.mint_api_key)
    return _auth_payload(tenant, user, api_key=raw_api_key, role=role, session_id=sess.id)


@router.post("/v1/auth/logout")
def logout(request: Request, response: Response, db: DbSession) -> dict:
    """Revoke the current browser session (if present) and clear the session cookie."""
    settings = get_settings()
    raw_session = request.cookies.get(SESSION_COOKIE_NAME, "")
    if raw_session:
        verify_cookie_csrf(request, settings)
    revoked = revoke_user_session(db, raw_session)
    if revoked:
        db.commit()
    clear_session_cookie(response, settings)
    response.delete_cookie("vs_key", path="/")
    return {"ok": True}


@router.post("/v1/auth/password-reset/request")
def password_reset_request(
    body: PasswordResetRequestIn, request: Request, background_tasks: BackgroundTasks, db: DbSession
) -> dict:
    """Issue a single-use password reset token and send it in the background without revealing account existence."""
    generic = {"ok": True, "detail": "if an account exists for that email, a password reset link has been sent"}
    try:
        email = normalize_email(body.email)
    except ValueError:
        _enforce_auth_rate_limit(request, "reset_request")
        return generic
    _enforce_auth_rate_limit(request, "reset_request", email=email)
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        return generic
    settings = get_settings()
    ttl_s = min(settings.auth_token_ttl_s, 3600)
    _, raw_token = create_auth_token(db, user.id, "password_reset", ttl_s)
    db.commit()
    reset_link = f"{settings.web_origin}/reset-password?token={raw_token}"
    background_tasks.add_task(
        deliver_auth_email,
        settings,
        kind="password_reset",
        to_email=email,
        link=reset_link,
        user_id=user.id,
    )
    audit("auth.password_reset_requested", tenant=str(user.tenant_id), user=str(user.id))
    return generic


@router.post("/v1/auth/password-reset/confirm")
def password_reset_confirm(body: PasswordResetConfirmIn, request: Request, db: DbSession) -> dict:
    """Reset the user's password with an atomically single-use reset token and revoke existing sessions."""
    _enforce_auth_rate_limit(request, "reset_confirm")
    tok = consume_auth_token(db, body.token, "password_reset")
    if tok is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired reset token")
    user = db.get(User, tok.user_id)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired reset token")
    user.password_hash = hash_password(body.new_password)
    revoke_all_user_sessions(db, user.id)
    db.commit()
    audit("auth.password_reset_completed", tenant=str(user.tenant_id), user=str(user.id))
    return {"ok": True}


@router.get("/v1/auth/me")
def auth_me(tenant_id: TenantId, request: Request, db: DbSession) -> dict:
    """Current authenticated workspace and user (exempt from payment_required gating)."""
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")
    user_id = getattr(request.state, "user_id", None)
    user = db.get(User, user_id) if user_id is not None else None
    if user is None:
        user = db.execute(select(User).where(User.tenant_id == tenant_id).limit(1)).scalar_one_or_none()
    session_id = getattr(request.state, "session_id", None)
    method = "session" if session_id is not None else "api_key"
    role = str(getattr(request.state, "role", "owner"))
    return _auth_payload(tenant, user, auth_method=method, role=role, session_id=session_id)


@router.post("/v1/auth/magic-link/request", status_code=status.HTTP_202_ACCEPTED)
def magic_link_request(
    body: MagicLinkRequestIn, request: Request, background_tasks: BackgroundTasks, db: DbSession
) -> dict:
    """Send a single-use passwordless magic sign-in link without revealing account existence."""
    generic = {"ok": True, "detail": "If an account exists for that email, a sign-in link has been sent."}
    try:
        email = normalize_email(body.email)
    except ValueError:
        _enforce_auth_rate_limit(request, "magic_request")
        return generic
    _enforce_auth_rate_limit(request, "magic_request", email=email)
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        return generic
    settings = get_settings()
    ttl_s = min(settings.auth_token_ttl_s, 900)
    _, raw_token = create_auth_token(db, user.id, "magic_login", ttl_s)
    db.commit()
    magic_link = f"{settings.web_origin}/auth/magic?token={raw_token}"
    background_tasks.add_task(
        deliver_auth_email,
        settings,
        kind="magic_login",
        to_email=email,
        link=magic_link,
        user_id=user.id,
    )
    audit("auth.magic_link_requested", tenant=str(user.tenant_id), user=str(user.id))
    return generic


@router.post("/v1/auth/magic-link/verify")
def magic_link_verify(body: MagicLinkVerifyIn, request: Request, response: Response, db: DbSession) -> dict:
    """Consume a single-use magic sign-in link atomically and issue a browser session cookie."""
    _enforce_auth_rate_limit(request, "magic_verify")
    tok = consume_auth_token(db, body.token, "magic_login")
    if tok is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired sign-in link")
    user = db.get(User, tok.user_id)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired sign-in link")
    active_tenant_id = user.tenant_id
    role = resolve_user_role(db, active_tenant_id, user.id) or user.role or "owner"
    tenant = db.get(Tenant, active_tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired sign-in link")
    if user.email_verified_at is None:
        user.email_verified_at = utcnow()
    settings = get_settings()
    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=tenant.id,
        auth_method="magic_link",
        user_agent=request.headers.get("user-agent"),
        ip_address=_client_ip(request),
    )
    raw_api_key: str | None = None
    if body.mint_api_key:
        _lock_tenant(db, tenant.id)
        if _active_keys(db, tenant.id) >= MAX_ACTIVE_KEYS:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"at most {MAX_ACTIVE_KEYS} active API keys per tenant; revoke one first",
            )
        _, raw_api_key = create_api_key(db, tenant.id, role=role, user_id=user.id)
    db.commit()
    set_session_cookie(response, raw_session, settings)
    response.delete_cookie("vs_key", path="/")
    audit("auth.magic_link_login", tenant=str(tenant.id), user=str(user.id), role=role)
    return _auth_payload(tenant, user, api_key=raw_api_key, auth_method="magic_link", role=role, session_id=sess.id)


@router.post("/v1/auth/welcome/exchange")
def welcome_exchange(
    body: WelcomeExchangeIn,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: DbSession,
) -> dict:
    """Server-verify a Polar `checkout_id`, provision instant passwordless access, and email a magic sign-in link."""
    from video_studio.api import BILLING_REFUSED, _polar
    from video_studio.billing import BillingError, polar_plan_for_product_id

    _enforce_auth_rate_limit(request, "welcome_exchange")
    settings = get_settings()

    caller_tenant_id: uuid.UUID | None = None
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
    if raw_cookie:
        existing_sess = lookup_active_session(db, raw_cookie)
        if existing_sess is not None:
            caller_tenant_id = existing_sess.tenant_id

    polar = _polar()
    try:
        checkout = polar.get_checkout(body.checkout_id.strip())
    except BillingError as exc:
        if exc.status == 404:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "checkout not found") from exc
        raise HTTPException(exc.status, BILLING_REFUSED) from exc

    checkout_status = str(checkout.get("status") or "").strip().lower()
    if checkout_status == "open":
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "checkout payment has not completed yet")
    if checkout_status not in ("confirmed", "succeeded"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"checkout is not redeemable (status: {checkout_status or 'unknown'})",
        )

    metadata = checkout.get("metadata") if isinstance(checkout.get("metadata"), dict) else {}
    customer_id = checkout.get("customer_id") if isinstance(checkout.get("customer_id"), str) else None
    customer_email = checkout.get("customer_email") if isinstance(checkout.get("customer_email"), str) else None
    customer_name = checkout.get("customer_name") if isinstance(checkout.get("customer_name"), str) else None
    product_id = checkout.get("product_id") if isinstance(checkout.get("product_id"), str) else None
    subscription_id = checkout.get("subscription_id") if isinstance(checkout.get("subscription_id"), str) else None
    tenant_hint = (
        metadata.get("tenant_id")
        if isinstance(metadata.get("tenant_id"), str) and metadata.get("tenant_id").strip()
        else (
            checkout.get("external_customer_id")
            if isinstance(checkout.get("external_customer_id"), str) and checkout.get("external_customer_id").strip()
            else None
        )
    )

    if caller_tenant_id is not None and tenant_hint:
        try:
            if uuid.UUID(tenant_hint) != caller_tenant_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "checkout not found")
        except ValueError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "checkout not found") from None

    plan = polar_plan_for_product_id(product_id, settings)
    if plan is None:
        meta_plan = metadata.get("plan")
        plan = (
            meta_plan
            if isinstance(meta_plan, str) and meta_plan in ("creator", "pro", "business", "self_hosted")
            else "pro"
        )

    try:
        tenant, user = provision_polar_account(
            db,
            email=customer_email,
            name=customer_name,
            plan=plan,
            polar_customer_id=customer_id,
            polar_subscription_id=subscription_id,
            tenant_id_hint=tenant_hint,
            activate=True,
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "checkout not found") from exc

    if caller_tenant_id is not None and tenant.id != caller_tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "checkout not found")

    role = resolve_user_role(db, tenant.id, user.id) if user is not None else "owner"
    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=tenant.id,
        auth_method="polar_checkout",
        user_agent=request.headers.get("user-agent"),
        ip_address=_client_ip(request),
    )

    magic_link_sent = False
    if user is not None:
        _, raw_magic = create_auth_token(db, user.id, "magic_login", settings.auth_token_ttl_s)
        magic_link = f"{settings.web_origin}/auth/magic?token={raw_magic}"
        background_tasks.add_task(
            deliver_auth_email,
            settings,
            kind="magic_login",
            to_email=user.email,
            link=magic_link,
            user_id=user.id,
        )
        magic_link_sent = True

    db.commit()
    set_session_cookie(response, raw_session, settings)
    response.delete_cookie("vs_key", path="/")
    audit("auth.welcome_exchange", tenant=str(tenant.id), plan=tenant.plan, checkout_id=body.checkout_id)
    payload = _auth_payload(
        tenant,
        user,
        auth_method="polar_checkout",
        role=role or "owner",
        session_id=sess.id,
    )
    payload["ok"] = True
    payload["checkout_id"] = body.checkout_id
    payload["magic_link_sent"] = magic_link_sent
    return payload
