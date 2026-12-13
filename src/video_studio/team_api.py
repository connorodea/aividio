"""Team workspaces, role management, email invites, server-side sessions, and business-plan OIDC SSO routes."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from video_studio import oidc as oidc_mod
from video_studio import team as team_mod
from video_studio.api import MAX_ACTIVE_KEYS, DbSession, TenantId, _active_keys, _lock_tenant
from video_studio.auth import (
    SESSION_COOKIE_NAME,
    clear_session_cookie,
    create_user_session,
    deliver_auth_email,
    hash_password,
    lookup_active_session,
    set_session_cookie,
    verify_password,
)
from video_studio.auth_api import _auth_payload, _client_ip, _enforce_auth_rate_limit
from video_studio.config import get_settings
from video_studio.db import (
    OidcProvider,
    TeamInvite,
    Tenant,
    User,
    UserSession,
    WorkspaceMembership,
    create_api_key,
    hash_key,
    utcnow,
)
from video_studio.observability import audit

router = APIRouter()

RoleLiteral = Literal["owner", "editor", "viewer"]
InviteStatusLiteral = Literal["pending", "accepted", "revoked", "expired"]


# ---------- Pydantic schemas ----------


class TeamWorkspaceOut(BaseModel):
    tenant_id: uuid.UUID
    name: str
    plan: str
    billing_status: str
    role: str
    member_count: int
    pending_invite_count: int
    active_session_count: int
    oidc_configured: bool
    oidc_enabled: bool
    oidc_slug: str | None


class TeamMemberOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    email: str
    display_name: str | None
    role: str
    email_verified: bool
    created_at: datetime
    updated_at: datetime


class TeamMemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: RoleLiteral | None = None
    display_name: str | None = Field(default=None, max_length=200)


class TeamInviteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    role: RoleLiteral = "editor"
    expires_in_hours: int = Field(default=168, ge=1, le=336)


class TeamInviteOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    email: str
    role: str
    status: str
    invited_by_user_id: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None
    revoked_at: datetime | None


class TeamInviteCreatedOut(TeamInviteOut):
    invite_token: str = Field(description="One-time invite token; shown only in this response")
    invite_url: str


class TeamInviteAcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=16, max_length=256)
    password: str | None = Field(default=None, min_length=1, max_length=128)
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    mint_api_key: bool = False


class AuthSessionOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    user_id: uuid.UUID | None
    email: str | None
    role: str
    auth_method: str
    user_agent: str | None
    ip_address: str | None
    created_at: datetime
    last_seen_at: datetime | None
    expires_at: datetime
    revoked_at: datetime | None
    active: bool
    current: bool


class AuthSessionRevokeAllIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID | None = None
    all_tenant: bool = False


class AuthWorkspaceSwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: uuid.UUID


class AuthWorkspaceOut(BaseModel):
    tenant_id: uuid.UUID
    name: str
    plan: str
    billing_status: str
    role: str
    current: bool


class OidcConfigPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=3, max_length=64)
    issuer: str = Field(min_length=8, max_length=512)
    client_id: str = Field(min_length=1, max_length=255)
    client_secret: str | None = Field(default=None, max_length=512)
    authorization_endpoint: str | None = Field(default=None, max_length=512)
    token_endpoint: str | None = Field(default=None, max_length=512)
    jwks_uri: str | None = Field(default=None, max_length=512)
    userinfo_endpoint: str | None = Field(default=None, max_length=512)
    scopes: str = Field(default="openid email profile", min_length=6, max_length=255)
    allowed_domains: list[str] = Field(default_factory=list)
    default_role: RoleLiteral = "viewer"
    auto_provision: bool = True
    enabled: bool = True


class OidcConfigOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    slug: str
    issuer: str
    client_id: str
    has_client_secret: bool
    authorization_endpoint: str | None
    token_endpoint: str | None
    jwks_uri: str | None
    userinfo_endpoint: str | None
    scopes: str
    allowed_domains: list[str]
    default_role: str
    auto_provision: bool
    enabled: bool
    callback_url: str
    created_at: datetime
    updated_at: datetime


class OidcStartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    return_to: str | None = Field(default=None, max_length=512)
    redirect_uri: str | None = Field(default=None, max_length=512)


class OidcStartOut(BaseModel):
    authorization_url: str
    state: str
    expires_at: datetime
    slug: str


class OidcCallbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=16, max_length=256)
    mint_api_key: bool = False


# ---------- Helpers ----------


def _caller_role(request: Request | None) -> str:
    return str(getattr(request.state, "role", "owner")) if request is not None else "owner"


def _require_owner(request: Request | None, role_override: str | None = None) -> None:
    role = role_override if role_override is not None else _caller_role(request)
    if role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "owner role required for this action")


def _raise_team_error(exc: team_mod.TeamError) -> None:
    raise HTTPException(exc.status_code, exc.detail) from exc


def _member_out(membership: WorkspaceMembership, user: User) -> TeamMemberOut:
    return TeamMemberOut(
        id=membership.id,
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=membership.role,
        email_verified=user.email_verified_at is not None,
        created_at=membership.created_at,
        updated_at=membership.updated_at,
    )


def _invite_out(invite: TeamInvite) -> TeamInviteOut:
    return TeamInviteOut(
        id=invite.id,
        tenant_id=invite.tenant_id,
        email=invite.email,
        role=invite.role,
        status=team_mod.effective_invite_status(invite),
        invited_by_user_id=invite.invited_by_user_id,
        created_at=invite.created_at,
        expires_at=invite.expires_at,
        accepted_at=invite.accepted_at,
        revoked_at=invite.revoked_at,
    )


def _session_out(
    db: Session,
    sess: UserSession,
    *,
    current_session_id: uuid.UUID | None,
    user_map: dict[uuid.UUID, User] | None = None,
) -> AuthSessionOut:
    from video_studio.auth import resolve_session_role

    now = utcnow()
    expires = sess.expires_at
    cmp_now = now.replace(tzinfo=None) if expires.tzinfo is None else now
    role = resolve_session_role(db, sess)
    active = sess.revoked_at is None and expires > cmp_now and role is not None
    user = None
    if sess.user_id is not None:
        user = user_map.get(sess.user_id) if user_map is not None else db.get(User, sess.user_id)
    return AuthSessionOut(
        id=sess.id,
        tenant_id=sess.tenant_id,
        user_id=sess.user_id,
        email=user.email if user is not None else None,
        role=role or "revoked",
        auth_method=sess.auth_method,
        user_agent=sess.user_agent,
        ip_address=sess.ip_address,
        created_at=sess.created_at,
        last_seen_at=sess.last_seen_at,
        expires_at=sess.expires_at,
        revoked_at=sess.revoked_at,
        active=active,
        current=current_session_id is not None and sess.id == current_session_id,
    )


def _oidc_out(provider: OidcProvider) -> OidcConfigOut:
    settings = get_settings()
    return OidcConfigOut(
        id=provider.id,
        tenant_id=provider.tenant_id,
        slug=provider.slug,
        issuer=provider.issuer,
        client_id=provider.client_id,
        has_client_secret=bool(provider.client_secret_sealed),
        authorization_endpoint=provider.authorization_endpoint,
        token_endpoint=provider.token_endpoint,
        jwks_uri=provider.jwks_uri,
        userinfo_endpoint=provider.userinfo_endpoint,
        scopes=provider.scopes,
        allowed_domains=list(provider.allowed_domains or []),
        default_role=provider.default_role,
        auto_provision=provider.auto_provision,
        enabled=provider.enabled,
        callback_url=oidc_mod.callback_url_for(settings, provider.slug),
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


# ---------- Workspace & member routes ----------


def get_workspace_summary(tenant_id: uuid.UUID, db: Session, *, role: str = "owner") -> TeamWorkspaceOut:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workspace not found")
    counts = team_mod.workspace_summary_counts(db, tenant_id)
    return TeamWorkspaceOut(
        tenant_id=tenant.id,
        name=tenant.name,
        plan=tenant.plan,
        billing_status=tenant.billing_status,
        role=role,
        member_count=counts["member_count"],
        pending_invite_count=counts["pending_invite_count"],
        active_session_count=counts["active_session_count"],
        oidc_configured=counts["oidc_configured"],
        oidc_enabled=counts["oidc_enabled"],
        oidc_slug=counts["oidc_slug"],
    )


@router.get("/v1/team/workspace", response_model=TeamWorkspaceOut)
def team_workspace(tenant_id: TenantId, request: Request, db: DbSession) -> TeamWorkspaceOut:
    return get_workspace_summary(tenant_id, db, role=_caller_role(request))


@router.get("/v1/team/members", response_model=list[TeamMemberOut])
def list_team_members(tenant_id: TenantId, db: DbSession) -> list[TeamMemberOut]:
    pairs = team_mod.list_members(db, tenant_id)
    return [_member_out(m, u) for m, u in pairs]


@router.get("/v1/team/members/{user_id}", response_model=TeamMemberOut)
def get_team_member(tenant_id: TenantId, user_id: uuid.UUID, db: DbSession) -> TeamMemberOut:
    pair = team_mod.get_member(db, tenant_id, user_id)
    if pair is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "member not found")
    return _member_out(pair[0], pair[1])


def update_team_member_impl(
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    body: TeamMemberUpdate,
    db: Session,
    *,
    caller_role: str = "owner",
) -> TeamMemberOut:
    _require_owner(None, caller_role)
    if body.role is None and body.display_name is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "provide at least one of role or display_name")
    _lock_tenant(db, tenant_id)
    try:
        membership, user = team_mod.update_member(
            db, tenant_id, user_id, role=body.role, display_name=body.display_name
        )
    except team_mod.TeamError as exc:
        _raise_team_error(exc)
    db.commit()
    audit("team.member_updated", tenant=str(tenant_id), target_user=str(user.id), role=membership.role)
    return _member_out(membership, user)


@router.patch("/v1/team/members/{user_id}", response_model=TeamMemberOut)
def update_team_member(
    tenant_id: TenantId,
    user_id: uuid.UUID,
    body: TeamMemberUpdate,
    request: Request,
    db: DbSession,
) -> TeamMemberOut:
    return update_team_member_impl(tenant_id, user_id, body, db, caller_role=_caller_role(request))


def remove_team_member_impl(
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    db: Session,
    *,
    caller_role: str = "owner",
) -> TeamMemberOut:
    _require_owner(None, caller_role)
    _lock_tenant(db, tenant_id)
    try:
        membership, user = team_mod.remove_member(db, tenant_id, user_id)
    except team_mod.TeamError as exc:
        _raise_team_error(exc)
    out = _member_out(membership, user)
    db.commit()
    audit("team.member_removed", tenant=str(tenant_id), target_user=str(user.id))
    return out


@router.delete("/v1/team/members/{user_id}", response_model=TeamMemberOut)
def remove_team_member(
    tenant_id: TenantId,
    user_id: uuid.UUID,
    request: Request,
    db: DbSession,
) -> TeamMemberOut:
    return remove_team_member_impl(tenant_id, user_id, db, caller_role=_caller_role(request))


# ---------- Team email invites ----------


@router.post("/v1/team/invites", status_code=status.HTTP_201_CREATED, response_model=TeamInviteCreatedOut)
def create_team_invite(
    tenant_id: TenantId,
    body: TeamInviteCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DbSession,
) -> TeamInviteCreatedOut:
    _require_owner(request)
    _lock_tenant(db, tenant_id, request)
    inviter_id = getattr(request.state, "user_id", None)
    try:
        invite, raw_token = team_mod.create_invite(
            db,
            tenant_id,
            email=body.email,
            role=body.role,
            invited_by_user_id=inviter_id,
            expires_in_hours=body.expires_in_hours,
        )
    except team_mod.TeamError as exc:
        _raise_team_error(exc)
    db.commit()

    settings = get_settings()
    invite_url = f"{settings.web_origin.rstrip('/')}/invites/accept?token={raw_token}"
    background_tasks.add_task(
        deliver_auth_email,
        settings,
        kind="team_invite",
        to_email=invite.email,
        link=invite_url,
        user_id=invite.id,
    )
    audit("team.invite_created", tenant=str(tenant_id), invite_id=str(invite.id), role=invite.role)
    return TeamInviteCreatedOut(
        **_invite_out(invite).model_dump(),
        invite_token=raw_token,
        invite_url=invite_url,
    )


def list_team_invites_impl(
    tenant_id: uuid.UUID,
    db: Session,
    *,
    status_filter: InviteStatusLiteral | None = None,
    caller_role: str = "owner",
) -> list[TeamInviteOut]:
    _require_owner(None, caller_role)
    invites = team_mod.list_invites(db, tenant_id, status_filter=status_filter)
    return [_invite_out(inv) for inv in invites]


@router.get("/v1/team/invites", response_model=list[TeamInviteOut])
def list_team_invites(
    tenant_id: TenantId,
    request: Request,
    db: DbSession,
    status_filter: Annotated[InviteStatusLiteral | None, Query(alias="status")] = None,
) -> list[TeamInviteOut]:
    return list_team_invites_impl(tenant_id, db, status_filter=status_filter, caller_role=_caller_role(request))


@router.get("/v1/team/invites/{invite_id}", response_model=TeamInviteOut)
def get_team_invite(
    tenant_id: TenantId,
    invite_id: uuid.UUID,
    request: Request,
    db: DbSession,
) -> TeamInviteOut:
    _require_owner(request)
    invite = team_mod.get_invite(db, tenant_id, invite_id)
    if invite is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "invite not found")
    return _invite_out(invite)


def revoke_team_invite_impl(
    tenant_id: uuid.UUID,
    invite_id: uuid.UUID,
    db: Session,
    *,
    caller_role: str = "owner",
) -> TeamInviteOut:
    _require_owner(None, caller_role)
    try:
        invite = team_mod.revoke_invite(db, tenant_id, invite_id)
    except team_mod.TeamError as exc:
        _raise_team_error(exc)
    db.commit()
    audit("team.invite_revoked", tenant=str(tenant_id), invite_id=str(invite.id))
    return _invite_out(invite)


@router.delete("/v1/team/invites/{invite_id}", response_model=TeamInviteOut)
def revoke_team_invite(
    tenant_id: TenantId,
    invite_id: uuid.UUID,
    request: Request,
    db: DbSession,
) -> TeamInviteOut:
    return revoke_team_invite_impl(tenant_id, invite_id, db, caller_role=_caller_role(request))


@router.post("/v1/auth/invites/accept")
def accept_team_invite(
    body: TeamInviteAcceptIn,
    request: Request,
    response: Response,
    db: DbSession,
) -> dict:
    """Accept a single-use email invite token, join the workspace with its role, and start a server-side session."""
    _enforce_auth_rate_limit(request, "invite_accept")

    # Peek before consuming so missing/invalid passwords do not burn a valid single-use invite token.
    peek = db.execute(select(TeamInvite).where(TeamInvite.token_hash == hash_key(body.token))).scalar_one_or_none()
    if peek is None or team_mod.effective_invite_status(peek) != "pending":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired invite token")

    existing_user = db.execute(select(User).where(User.email == peek.email)).scalar_one_or_none()
    if existing_user is None:
        if not body.password or len(body.password) < 8:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "password (8-128 characters) is required to create your account",
            )
    else:
        # Existing user must prove ownership of their account via password or active browser session.
        raw_sess = request.cookies.get(SESSION_COOKIE_NAME, "")
        active_sess = lookup_active_session(db, raw_sess) if raw_sess else None
        same_user_session = active_sess is not None and active_sess.user_id == existing_user.id
        if not same_user_session:
            if not body.password or not verify_password(body.password, existing_user.password_hash):
                raise HTTPException(
                    status.HTTP_401_UNAUTHORIZED,
                    "existing account password required to accept this invitation",
                )

    invite = team_mod.consume_invite_token(db, body.token)
    if invite is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired invite token")

    tenant = db.get(Tenant, invite.tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired invite token")

    now = utcnow()
    user = db.execute(select(User).where(User.email == invite.email)).scalar_one_or_none()
    if user is None:
        assert body.password is not None
        user = User(
            tenant_id=tenant.id,
            email=invite.email,
            display_name=(body.display_name or "").strip()[:200] or None,
            role=invite.role,
            password_hash=hash_password(body.password),
            email_verified_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        db.flush()
    else:
        if body.display_name and not user.display_name:
            user.display_name = body.display_name.strip()[:200] or None
        if user.email_verified_at is None:
            user.email_verified_at = now

    membership = team_mod.ensure_membership(
        db, tenant.id, user, role=invite.role, invited_by_user_id=invite.invited_by_user_id
    )
    membership.role = invite.role
    membership.updated_at = now

    settings = get_settings()
    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=tenant.id,
        auth_method="invite",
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
        _, raw_api_key = create_api_key(db, tenant.id, role=membership.role, user_id=user.id)

    db.commit()
    set_session_cookie(response, raw_session, settings)
    response.delete_cookie("vs_key", path="/")
    audit("team.invite_accepted", tenant=str(tenant.id), user=str(user.id), role=membership.role)
    return _auth_payload(
        tenant,
        user,
        api_key=raw_api_key,
        auth_method="session",
        role=membership.role,
        session_id=sess.id,
    )


# ---------- Server-side sessions & workspace switching ----------


@router.post("/v1/auth/sessions", status_code=status.HTTP_201_CREATED, response_model=AuthSessionOut)
def create_auth_session(
    tenant_id: TenantId,
    request: Request,
    response: Response,
    db: DbSession,
) -> AuthSessionOut:
    """Exchange a valid Bearer API key (or existing session) for a server-side `vs_session` cookie."""
    settings = get_settings()
    user_id = getattr(request.state, "user_id", None)
    api_key_id = getattr(request.state, "api_key_id", None)
    user = db.get(User, user_id) if user_id is not None else None
    auth_method = "api_key" if api_key_id is not None else "session"
    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        auth_method=auth_method,
        user_agent=request.headers.get("user-agent"),
        ip_address=_client_ip(request),
    )
    db.commit()
    set_session_cookie(response, raw_session, settings)
    # Explicitly clear any legacy raw API-key cookie so browser dashboards move cleanly to server-side sessions.
    response.delete_cookie("vs_key", path="/")
    audit("auth.session_created", tenant=str(tenant_id), session_id=str(sess.id), auth_method=auth_method)
    return _session_out(db, sess, current_session_id=sess.id)


def list_auth_sessions_impl(
    tenant_id: uuid.UUID,
    db: Session,
    *,
    caller_role: str = "owner",
    caller_user_id: uuid.UUID | None = None,
    current_session_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    include_revoked: bool = False,
) -> list[AuthSessionOut]:
    stmt = select(UserSession).where(UserSession.tenant_id == tenant_id)
    if caller_role != "owner":
        if caller_user_id is not None:
            stmt = stmt.where(UserSession.user_id == caller_user_id)
        elif current_session_id is not None:
            stmt = stmt.where(UserSession.id == current_session_id)
        else:
            return []
    elif user_id is not None:
        stmt = stmt.where(UserSession.user_id == user_id)
    if not include_revoked:
        stmt = stmt.where(UserSession.revoked_at.is_(None))
    sessions = db.execute(stmt.order_by(UserSession.created_at.desc(), UserSession.id)).scalars().all()
    user_ids = {s.user_id for s in sessions if s.user_id is not None}
    user_map: dict[uuid.UUID, User] = {}
    if user_ids:
        for u in db.execute(select(User).where(User.id.in_(user_ids))).scalars().all():
            user_map[u.id] = u
    return [_session_out(db, s, current_session_id=current_session_id, user_map=user_map) for s in sessions]


@router.get("/v1/auth/sessions", response_model=list[AuthSessionOut])
def list_auth_sessions(
    tenant_id: TenantId,
    request: Request,
    db: DbSession,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    include_revoked: Annotated[bool, Query()] = False,
) -> list[AuthSessionOut]:
    return list_auth_sessions_impl(
        tenant_id,
        db,
        caller_role=_caller_role(request),
        caller_user_id=getattr(request.state, "user_id", None),
        current_session_id=getattr(request.state, "session_id", None),
        user_id=user_id,
        include_revoked=include_revoked,
    )


def revoke_auth_session_impl(
    tenant_id: uuid.UUID,
    session_id: uuid.UUID,
    db: Session,
    *,
    caller_role: str = "owner",
    caller_user_id: uuid.UUID | None = None,
    current_session_id: uuid.UUID | None = None,
) -> tuple[AuthSessionOut, bool]:
    sess = db.execute(
        select(UserSession).where(UserSession.id == session_id, UserSession.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if sess is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "session not found")
    if caller_role != "owner":
        is_own = (caller_user_id is not None and sess.user_id == caller_user_id) or (
            current_session_id is not None and sess.id == current_session_id
        )
        if not is_own:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "session not found")
    if sess.revoked_at is None:
        sess.revoked_at = utcnow()
        db.commit()
    revoked_current = current_session_id is not None and sess.id == current_session_id
    audit("auth.session_revoked", tenant=str(tenant_id), session_id=str(sess.id))
    return _session_out(db, sess, current_session_id=current_session_id), revoked_current


@router.delete("/v1/auth/sessions/{session_id}", response_model=AuthSessionOut)
def revoke_auth_session(
    tenant_id: TenantId,
    session_id: uuid.UUID,
    request: Request,
    response: Response,
    db: DbSession,
) -> AuthSessionOut:
    out, revoked_current = revoke_auth_session_impl(
        tenant_id,
        session_id,
        db,
        caller_role=_caller_role(request),
        caller_user_id=getattr(request.state, "user_id", None),
        current_session_id=getattr(request.state, "session_id", None),
    )
    if revoked_current:
        clear_session_cookie(response, get_settings())
    return out


@router.post("/v1/auth/sessions/revoke-all")
def revoke_all_auth_sessions(
    tenant_id: TenantId,
    request: Request,
    response: Response,
    db: DbSession,
    body: AuthSessionRevokeAllIn | None = None,
) -> dict:
    req = body or AuthSessionRevokeAllIn()
    caller_role = _caller_role(request)
    caller_user_id = getattr(request.state, "user_id", None)
    current_session_id = getattr(request.state, "session_id", None)

    stmt = update(UserSession).where(UserSession.tenant_id == tenant_id, UserSession.revoked_at.is_(None))
    clear_cookie = False
    if req.all_tenant:
        _require_owner(request, caller_role)
        clear_cookie = current_session_id is not None
    elif req.user_id is not None:
        if req.user_id != caller_user_id:
            _require_owner(request, caller_role)
        stmt = stmt.where(UserSession.user_id == req.user_id)
        clear_cookie = caller_user_id == req.user_id and current_session_id is not None
    elif caller_user_id is not None:
        stmt = stmt.where(UserSession.user_id == caller_user_id)
        clear_cookie = current_session_id is not None
    elif current_session_id is not None:
        stmt = stmt.where(UserSession.id == current_session_id)
        clear_cookie = True
    else:
        _require_owner(request, caller_role)

    res = db.execute(stmt.values(revoked_at=utcnow()))
    db.commit()
    revoked = int(res.rowcount or 0)
    if clear_cookie:
        clear_session_cookie(response, get_settings())
    audit("auth.sessions_revoked_all", tenant=str(tenant_id), count=revoked, all_tenant=req.all_tenant)
    return {"ok": True, "revoked": revoked}


@router.post("/v1/auth/sessions/switch")
def switch_workspace_session(
    body: AuthWorkspaceSwitchIn,
    tenant_id: TenantId,
    request: Request,
    response: Response,
    db: DbSession,
) -> dict:
    """Switch the active workspace for a user belonging to multiple tenants, rotating the server-side session."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "workspace switching requires a user session")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")

    role = team_mod.resolve_user_role(db, body.tenant_id, user.id)
    if role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workspace not found")
    target_tenant = db.get(Tenant, body.tenant_id)
    if target_tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workspace not found")

    old_session_id = getattr(request.state, "session_id", None)
    if old_session_id is not None:
        old = db.get(UserSession, old_session_id)
        if old is not None and old.revoked_at is None:
            old.revoked_at = utcnow()

    settings = get_settings()
    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=target_tenant.id,
        auth_method="session",
        user_agent=request.headers.get("user-agent"),
        ip_address=_client_ip(request),
    )
    db.commit()
    set_session_cookie(response, raw_session, settings)
    audit(
        "auth.workspace_switched",
        from_tenant=str(tenant_id),
        to_tenant=str(target_tenant.id),
        user=str(user.id),
        role=role,
    )
    return _auth_payload(target_tenant, user, auth_method="session", role=role, session_id=sess.id)


@router.get("/v1/auth/workspaces", response_model=list[AuthWorkspaceOut])
def list_auth_workspaces(tenant_id: TenantId, request: Request, db: DbSession) -> list[AuthWorkspaceOut]:
    user_id = getattr(request.state, "user_id", None)
    if user_id is not None:
        rows = team_mod.list_user_workspaces(db, user_id)
        return [
            AuthWorkspaceOut(
                tenant_id=t.id,
                name=t.name,
                plan=t.plan,
                billing_status=t.billing_status,
                role=r,
                current=t.id == tenant_id,
            )
            for t, r in rows
        ]
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        return []
    return [
        AuthWorkspaceOut(
            tenant_id=tenant.id,
            name=tenant.name,
            plan=tenant.plan,
            billing_status=tenant.billing_status,
            role=_caller_role(request),
            current=True,
        )
    ]


# ---------- Business-plan OIDC SSO ----------


def get_oidc_config_impl(tenant_id: uuid.UUID, db: Session, *, caller_role: str = "owner") -> OidcConfigOut:
    _require_owner(None, caller_role)
    provider = db.execute(select(OidcProvider).where(OidcProvider.tenant_id == tenant_id)).scalar_one_or_none()
    if provider is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OIDC SSO is not configured for this workspace")
    return _oidc_out(provider)


@router.get("/v1/team/sso/oidc", response_model=OidcConfigOut)
def get_oidc_config(tenant_id: TenantId, request: Request, db: DbSession) -> OidcConfigOut:
    return get_oidc_config_impl(tenant_id, db, caller_role=_caller_role(request))


@router.put("/v1/team/sso/oidc", response_model=OidcConfigOut)
def put_oidc_config(
    tenant_id: TenantId,
    body: OidcConfigPut,
    request: Request,
    db: DbSession,
) -> OidcConfigOut:
    _require_owner(request)
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workspace not found")
    try:
        provider = oidc_mod.upsert_oidc_provider(
            db,
            tenant,
            get_settings(),
            slug=body.slug,
            issuer=body.issuer,
            client_id=body.client_id,
            client_secret=body.client_secret,
            authorization_endpoint=body.authorization_endpoint,
            token_endpoint=body.token_endpoint,
            jwks_uri=body.jwks_uri,
            userinfo_endpoint=body.userinfo_endpoint,
            scopes=body.scopes,
            allowed_domains=body.allowed_domains,
            default_role=body.default_role,
            auto_provision=body.auto_provision,
            enabled=body.enabled,
        )
    except team_mod.TeamError as exc:
        _raise_team_error(exc)
    db.commit()
    audit("team.oidc_configured", tenant=str(tenant_id), slug=provider.slug, enabled=provider.enabled)
    return _oidc_out(provider)


@router.delete("/v1/team/sso/oidc", status_code=status.HTTP_204_NO_CONTENT)
def delete_oidc_config(tenant_id: TenantId, request: Request, db: DbSession) -> Response:
    _require_owner(request)
    provider = db.execute(select(OidcProvider).where(OidcProvider.tenant_id == tenant_id)).scalar_one_or_none()
    if provider is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OIDC SSO is not configured for this workspace")
    slug = provider.slug
    db.delete(provider)
    db.commit()
    audit("team.oidc_deleted", tenant=str(tenant_id), slug=slug)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/auth/oidc/{slug}/start", response_model=OidcStartOut)
def oidc_start(
    slug: str,
    request: Request,
    db: DbSession,
    body: OidcStartIn | None = None,
) -> OidcStartOut:
    """Start an OIDC PKCE authorization-code login flow for a business-plan workspace."""
    _enforce_auth_rate_limit(request, "oidc_start")
    req = body or OidcStartIn()
    try:
        result = oidc_mod.start_oidc_login(
            db,
            slug,
            get_settings(),
            return_to=req.return_to,
            redirect_uri=req.redirect_uri,
        )
    except team_mod.TeamError as exc:
        _raise_team_error(exc)
    db.commit()
    audit("auth.oidc_started", tenant=result["tenant_id"], slug=result["slug"])
    return OidcStartOut(
        authorization_url=result["authorization_url"],
        state=result["state"],
        expires_at=result["expires_at"],
        slug=result["slug"],
    )


@router.post("/v1/auth/oidc/{slug}/callback")
def oidc_callback(
    slug: str,
    body: OidcCallbackIn,
    request: Request,
    response: Response,
    db: DbSession,
) -> dict:
    """Complete OIDC PKCE callback, verify ID token via JWKS, and mint a server-side `vs_session` cookie."""
    _enforce_auth_rate_limit(request, "oidc_callback")
    settings = get_settings()
    try:
        tenant, user, role, return_to = oidc_mod.complete_oidc_callback(
            db,
            slug,
            settings,
            code=body.code,
            state=body.state,
        )
    except team_mod.TeamError as exc:
        _raise_team_error(exc)

    sess, raw_session = create_user_session(
        db,
        user,
        settings.auth_session_ttl_s,
        tenant_id=tenant.id,
        auth_method="oidc",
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
    audit("auth.oidc_login", tenant=str(tenant.id), user=str(user.id), role=role)
    payload = _auth_payload(
        tenant,
        user,
        api_key=raw_api_key,
        auth_method="oidc",
        role=role,
        session_id=sess.id,
    )
    if return_to is not None:
        payload["return_to"] = return_to
    return payload
