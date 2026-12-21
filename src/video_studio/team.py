"""Team workspace domain logic: roles, memberships, email invites, and server-side session helpers."""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from video_studio.auth import normalize_email
from video_studio.db import (
    TEAM_ROLE_RANK,
    TEAM_ROLES,
    ApiKey,
    OidcProvider,
    TeamInvite,
    Tenant,
    User,
    UserSession,
    WorkspaceMembership,
    hash_key,
    utcnow,
)

INVITE_TOKEN_PREFIX = "vsi_"  # noqa: S105 - public token prefix, not a secret
MAX_PENDING_INVITES_PER_TENANT = 100


class TeamError(ValueError):
    """Domain error with an HTTP status code for team workspace operations."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def normalize_role(role: str) -> str:
    cleaned = role.strip().lower()
    if cleaned not in TEAM_ROLES:
        raise TeamError(422, f"invalid role {role!r}; choose one of {', '.join(TEAM_ROLES)}")
    return cleaned


def has_role(actual: str, minimum: str) -> bool:
    return TEAM_ROLE_RANK.get(actual, 0) >= TEAM_ROLE_RANK.get(minimum, 99)


def _cmp_now(db: Session, now: datetime) -> datetime:
    return now.replace(tzinfo=None) if db.bind is not None and db.bind.dialect.name == "sqlite" else now


def _is_expired(expires_at: datetime, now: datetime) -> bool:
    cmp_now = now.replace(tzinfo=None) if expires_at.tzinfo is None else now
    return expires_at <= cmp_now


def effective_invite_status(invite: TeamInvite, now: datetime | None = None) -> str:
    current = now or utcnow()
    if invite.status == "pending" and _is_expired(invite.expires_at, current):
        return "expired"
    return invite.status


def ensure_membership(
    db: Session,
    tenant_id: uuid.UUID,
    user: User,
    *,
    role: str | None = None,
    invited_by_user_id: uuid.UUID | None = None,
) -> WorkspaceMembership:
    existing = db.execute(
        select(WorkspaceMembership).where(
            WorkspaceMembership.tenant_id == tenant_id,
            WorkspaceMembership.user_id == user.id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    resolved_role = normalize_role(role or user.role or "owner")
    now = utcnow()
    membership = WorkspaceMembership(
        tenant_id=tenant_id,
        user_id=user.id,
        role=resolved_role,
        invited_by_user_id=invited_by_user_id,
        created_at=now,
        updated_at=now,
    )
    db.add(membership)
    db.flush()
    return membership


def sync_tenant_legacy_users(db: Session, tenant_id: uuid.UUID) -> None:
    """Backfill membership rows for any legacy User whose primary tenant is tenant_id and has no memberships."""
    legacy_users = (
        db.execute(
            select(User).where(
                User.tenant_id == tenant_id,
                ~User.id.in_(select(WorkspaceMembership.user_id)),
            )
        )
        .scalars()
        .all()
    )
    for user in legacy_users:
        ensure_membership(db, tenant_id, user, role=user.role or "owner")


def resolve_user_role(db: Session, tenant_id: uuid.UUID, user_id: uuid.UUID) -> str | None:
    membership = db.execute(
        select(WorkspaceMembership).where(
            WorkspaceMembership.tenant_id == tenant_id,
            WorkspaceMembership.user_id == user_id,
        )
    ).scalar_one_or_none()
    if membership is not None:
        return membership.role
    user = db.get(User, user_id)
    if user is None:
        return None
    has_any = (
        db.execute(
            select(WorkspaceMembership.id).where(WorkspaceMembership.user_id == user_id).limit(1)
        ).scalar_one_or_none()
        is not None
    )
    if not has_any and user.tenant_id == tenant_id:
        return user.role or "owner"
    return None


def list_members(db: Session, tenant_id: uuid.UUID) -> list[tuple[WorkspaceMembership, User]]:
    sync_tenant_legacy_users(db, tenant_id)
    rows = db.execute(
        select(WorkspaceMembership, User)
        .join(User, User.id == WorkspaceMembership.user_id)
        .where(WorkspaceMembership.tenant_id == tenant_id)
        .order_by(WorkspaceMembership.created_at, User.email)
    ).all()
    return [(m, u) for m, u in rows]


def get_member(db: Session, tenant_id: uuid.UUID, user_id: uuid.UUID) -> tuple[WorkspaceMembership, User] | None:
    sync_tenant_legacy_users(db, tenant_id)
    row = db.execute(
        select(WorkspaceMembership, User)
        .join(User, User.id == WorkspaceMembership.user_id)
        .where(WorkspaceMembership.tenant_id == tenant_id, WorkspaceMembership.user_id == user_id)
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1]


def count_owners(db: Session, tenant_id: uuid.UUID) -> int:
    sync_tenant_legacy_users(db, tenant_id)
    return int(
        db.execute(
            select(func.count(WorkspaceMembership.id)).where(
                WorkspaceMembership.tenant_id == tenant_id,
                WorkspaceMembership.role == "owner",
            )
        ).scalar_one()
    )


def update_member(
    db: Session,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    role: str | None = None,
    display_name: str | None = None,
) -> tuple[WorkspaceMembership, User]:
    pair = get_member(db, tenant_id, user_id)
    if pair is None:
        raise TeamError(404, "member not found")
    membership, user = pair
    if role is not None:
        new_role = normalize_role(role)
        if membership.role == "owner" and new_role != "owner" and count_owners(db, tenant_id) <= 1:
            raise TeamError(409, "cannot demote the workspace's last owner")
        membership.role = new_role
        membership.updated_at = utcnow()
        if user.tenant_id == tenant_id:
            user.role = new_role
            user.updated_at = utcnow()
    if display_name is not None:
        cleaned = display_name.strip()
        user.display_name = cleaned or None
        user.updated_at = utcnow()
    db.flush()
    return membership, user


def remove_member(db: Session, tenant_id: uuid.UUID, user_id: uuid.UUID) -> tuple[WorkspaceMembership, User]:
    pair = get_member(db, tenant_id, user_id)
    if pair is None:
        raise TeamError(404, "member not found")
    membership, user = pair
    if membership.role == "owner" and count_owners(db, tenant_id) <= 1:
        raise TeamError(409, "cannot remove the workspace's last owner")
    now = utcnow()
    # Revoke active server-side sessions and user-scoped API keys in this tenant immediately.
    db.execute(
        update(UserSession)
        .where(
            UserSession.tenant_id == tenant_id,
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    db.execute(
        update(ApiKey)
        .where(
            ApiKey.tenant_id == tenant_id,
            ApiKey.user_id == user_id,
            ApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    db.delete(membership)
    db.flush()
    return membership, user


def create_invite(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    email: str,
    role: str = "editor",
    invited_by_user_id: uuid.UUID | None = None,
    expires_in_hours: int = 168,
) -> tuple[TeamInvite, str]:
    try:
        norm_email = normalize_email(email)
    except ValueError as exc:
        raise TeamError(422, str(exc)) from exc
    norm_role = normalize_role(role)
    if expires_in_hours < 1 or expires_in_hours > 336:
        raise TeamError(422, "expires_in_hours must be between 1 and 336")

    sync_tenant_legacy_users(db, tenant_id)
    existing_member = db.execute(
        select(WorkspaceMembership.id)
        .join(User, User.id == WorkspaceMembership.user_id)
        .where(WorkspaceMembership.tenant_id == tenant_id, User.email == norm_email)
    ).scalar_one_or_none()
    if existing_member is not None:
        raise TeamError(409, "user is already a member of this workspace")

    now = utcnow()
    cmp_now = _cmp_now(db, now)
    existing_pending = db.execute(
        select(TeamInvite.id).where(
            TeamInvite.tenant_id == tenant_id,
            TeamInvite.email == norm_email,
            TeamInvite.status == "pending",
            TeamInvite.revoked_at.is_(None),
            TeamInvite.expires_at > cmp_now,
        )
    ).scalar_one_or_none()
    if existing_pending is not None:
        raise TeamError(409, "a pending invite already exists for this email")

    pending_count = int(
        db.execute(
            select(func.count(TeamInvite.id)).where(
                TeamInvite.tenant_id == tenant_id,
                TeamInvite.status == "pending",
                TeamInvite.revoked_at.is_(None),
                TeamInvite.expires_at > cmp_now,
            )
        ).scalar_one()
    )
    if pending_count >= MAX_PENDING_INVITES_PER_TENANT:
        raise TeamError(
            429,
            f"at most {MAX_PENDING_INVITES_PER_TENANT} pending invites per workspace; revoke unused invites first",
        )

    raw_token = INVITE_TOKEN_PREFIX + secrets.token_urlsafe(32)
    invite = TeamInvite(
        tenant_id=tenant_id,
        email=norm_email,
        role=norm_role,
        token_hash=hash_key(raw_token),
        invited_by_user_id=invited_by_user_id,
        status="pending",
        created_at=now,
        expires_at=now + timedelta(hours=expires_in_hours),
    )
    db.add(invite)
    db.flush()
    return invite, raw_token


def list_invites(db: Session, tenant_id: uuid.UUID, *, status_filter: str | None = None) -> list[TeamInvite]:
    invites = (
        db.execute(
            select(TeamInvite)
            .where(TeamInvite.tenant_id == tenant_id)
            .order_by(TeamInvite.created_at.desc(), TeamInvite.id)
        )
        .scalars()
        .all()
    )
    if status_filter is None:
        return list(invites)
    now = utcnow()
    return [inv for inv in invites if effective_invite_status(inv, now) == status_filter]


def get_invite(db: Session, tenant_id: uuid.UUID, invite_id: uuid.UUID) -> TeamInvite | None:
    return db.execute(
        select(TeamInvite).where(TeamInvite.tenant_id == tenant_id, TeamInvite.id == invite_id)
    ).scalar_one_or_none()


def revoke_invite(db: Session, tenant_id: uuid.UUID, invite_id: uuid.UUID) -> TeamInvite:
    invite = get_invite(db, tenant_id, invite_id)
    if invite is None:
        raise TeamError(404, "invite not found")
    if invite.status == "accepted":
        raise TeamError(409, "cannot revoke an accepted invite")
    if invite.status != "revoked":
        invite.status = "revoked"
        invite.revoked_at = utcnow()
        db.flush()
    return invite


def consume_invite_token(db: Session, raw_token: str) -> TeamInvite | None:
    """Atomically consume a single-use, unexpired pending team invite token."""
    if not raw_token:
        return None
    now = utcnow()
    cmp_now = _cmp_now(db, now)
    invite_id = db.execute(
        update(TeamInvite)
        .where(
            TeamInvite.token_hash == hash_key(raw_token),
            TeamInvite.status == "pending",
            TeamInvite.revoked_at.is_(None),
            TeamInvite.expires_at > cmp_now,
        )
        .values(status="accepted", accepted_at=now)
        .returning(TeamInvite.id)
    ).scalar_one_or_none()
    if invite_id is None:
        return None
    return db.get(TeamInvite, invite_id)


def list_user_workspaces(db: Session, user_id: uuid.UUID) -> list[tuple[Tenant, str]]:
    rows = db.execute(
        select(Tenant, WorkspaceMembership.role)
        .join(WorkspaceMembership, WorkspaceMembership.tenant_id == Tenant.id)
        .where(WorkspaceMembership.user_id == user_id)
        .order_by(WorkspaceMembership.created_at, Tenant.name)
    ).all()
    if rows:
        return [(t, r) for t, r in rows]
    user = db.get(User, user_id)
    if user is None:
        return []
    tenant = db.get(Tenant, user.tenant_id)
    if tenant is None:
        return []
    return [(tenant, user.role or "owner")]


def workspace_summary_counts(db: Session, tenant_id: uuid.UUID) -> dict:
    """Compute live counts for a tenant workspace from its own DB rows (no fixed values)."""
    sync_tenant_legacy_users(db, tenant_id)
    now = utcnow()
    cmp_now = _cmp_now(db, now)
    member_count = int(
        db.execute(
            select(func.count(WorkspaceMembership.id)).where(WorkspaceMembership.tenant_id == tenant_id)
        ).scalar_one()
    )
    pending_invite_count = int(
        db.execute(
            select(func.count(TeamInvite.id)).where(
                TeamInvite.tenant_id == tenant_id,
                TeamInvite.status == "pending",
                TeamInvite.revoked_at.is_(None),
                TeamInvite.expires_at > cmp_now,
            )
        ).scalar_one()
    )
    active_session_count = int(
        db.execute(
            select(func.count(UserSession.id)).where(
                UserSession.tenant_id == tenant_id,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > cmp_now,
            )
        ).scalar_one()
    )
    oidc = db.execute(select(OidcProvider).where(OidcProvider.tenant_id == tenant_id)).scalar_one_or_none()
    return {
        "member_count": member_count,
        "pending_invite_count": pending_invite_count,
        "active_session_count": active_session_count,
        "oidc_configured": oidc is not None,
        "oidc_enabled": bool(oidc is not None and oidc.enabled),
        "oidc_slug": oidc.slug if oidc is not None else None,
    }
