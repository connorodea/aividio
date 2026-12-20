"""Team workspaces GraphQL slice: workspace summary, members, invites, sessions, and OIDC SSO config."""

import uuid
from datetime import datetime

import strawberry

from video_studio import team_api
from video_studio.gql.context import Info, body, from_rest, rest


@strawberry.type
class TeamWorkspace:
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

    @classmethod
    def of(cls, out: team_api.TeamWorkspaceOut) -> "TeamWorkspace":
        return from_rest(cls, out)


@strawberry.type
class TeamMember:
    id: uuid.UUID
    user_id: uuid.UUID
    email: str
    display_name: str | None
    role: str
    email_verified: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: team_api.TeamMemberOut) -> "TeamMember":
        return from_rest(cls, out)


@strawberry.type
class TeamInvite:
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

    @classmethod
    def of(cls, out: team_api.TeamInviteOut) -> "TeamInvite":
        return from_rest(cls, out)


@strawberry.type
class AuthSession:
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

    @classmethod
    def of(cls, out: team_api.AuthSessionOut) -> "AuthSession":
        return from_rest(cls, out)


@strawberry.type
class OidcConfig:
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

    @classmethod
    def of(cls, out: team_api.OidcConfigOut) -> "OidcConfig":
        return from_rest(cls, out)


@strawberry.type
class TeamQuery:
    @strawberry.field
    def team_workspace(self, info: Info) -> TeamWorkspace:
        out = rest(
            team_api.get_workspace_summary,
            info.context.tenant_id,
            info.context.db,
            role=info.context.role,
        )
        return TeamWorkspace.of(out)

    @strawberry.field
    def team_members(self, info: Info) -> list[TeamMember]:
        outs = rest(team_api.list_team_members, info.context.tenant_id, info.context.db)
        return [TeamMember.of(o) for o in outs]

    @strawberry.field
    def team_member(self, info: Info, user_id: uuid.UUID) -> TeamMember:
        out = rest(team_api.get_team_member, info.context.tenant_id, user_id, info.context.db)
        return TeamMember.of(out)

    @strawberry.field
    def team_invites(self, info: Info, status: str | None = None) -> list[TeamInvite]:
        outs = rest(
            team_api.list_team_invites_impl,
            info.context.tenant_id,
            info.context.db,
            status_filter=status,
            caller_role=info.context.role,
        )
        return [TeamInvite.of(o) for o in outs]

    @strawberry.field
    def auth_sessions(
        self,
        info: Info,
        user_id: uuid.UUID | None = None,
        include_revoked: bool = False,
    ) -> list[AuthSession]:
        outs = rest(
            team_api.list_auth_sessions_impl,
            info.context.tenant_id,
            info.context.db,
            caller_role=info.context.role,
            caller_user_id=info.context.user_id,
            current_session_id=info.context.session_id,
            user_id=user_id,
            include_revoked=include_revoked,
        )
        return [AuthSession.of(o) for o in outs]

    @strawberry.field
    def team_oidc_config(self, info: Info) -> OidcConfig:
        out = rest(
            team_api.get_oidc_config_impl,
            info.context.tenant_id,
            info.context.db,
            caller_role=info.context.role,
        )
        return OidcConfig.of(out)


@strawberry.type
class TeamMutation:
    @strawberry.mutation
    def update_team_member_role(
        self,
        info: Info,
        user_id: uuid.UUID,
        role: str,
        display_name: str | None = None,
    ) -> TeamMember:
        req = body(team_api.TeamMemberUpdate, role=role, display_name=display_name)
        out = rest(
            team_api.update_team_member_impl,
            info.context.tenant_id,
            user_id,
            req,
            info.context.db,
            caller_role=info.context.role,
        )
        return TeamMember.of(out)

    @strawberry.mutation
    def remove_team_member(self, info: Info, user_id: uuid.UUID) -> TeamMember:
        out = rest(
            team_api.remove_team_member_impl,
            info.context.tenant_id,
            user_id,
            info.context.db,
            caller_role=info.context.role,
        )
        return TeamMember.of(out)

    @strawberry.mutation
    def revoke_team_invite(self, info: Info, invite_id: uuid.UUID) -> TeamInvite:
        out = rest(
            team_api.revoke_team_invite_impl,
            info.context.tenant_id,
            invite_id,
            info.context.db,
            caller_role=info.context.role,
        )
        return TeamInvite.of(out)

    @strawberry.mutation
    def revoke_auth_session(self, info: Info, session_id: uuid.UUID) -> AuthSession:
        out, _ = rest(
            team_api.revoke_auth_session_impl,
            info.context.tenant_id,
            session_id,
            info.context.db,
            caller_role=info.context.role,
            caller_user_id=info.context.user_id,
            current_session_id=info.context.session_id,
        )
        return AuthSession.of(out)


QUERY = TeamQuery
MUTATION = TeamMutation
