"""Team workspaces: roles, memberships, invites, enriched server-side sessions, and business-plan OIDC SSO.

Revision ID: team_workspaces_01
Revises: render_templates_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "team_workspaces_01"
down_revision = "render_templates_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("display_name", sa.String(200), nullable=True))
    op.add_column("users", sa.Column("role", sa.String(16), nullable=False, server_default="owner"))

    with op.batch_alter_table("api_keys") as batch_op:
        batch_op.add_column(sa.Column("user_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("role", sa.String(16), nullable=False, server_default="owner"))
        batch_op.create_foreign_key("fk_api_keys_user_id", "users", ["user_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_api_keys_user_id", "api_keys", ["user_id"])

    with op.batch_alter_table("user_sessions") as batch_op:
        batch_op.alter_column("user_id", existing_type=sa.Uuid(), nullable=True)
        batch_op.add_column(sa.Column("api_key_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("auth_method", sa.String(24), nullable=False, server_default="password"))
        batch_op.add_column(sa.Column("user_agent", sa.String(255), nullable=True))
        batch_op.add_column(sa.Column("ip_address", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_foreign_key(
            "fk_user_sessions_api_key_id", "api_keys", ["api_key_id"], ["id"], ondelete="CASCADE"
        )
    op.create_index("ix_user_sessions_api_key_id", "user_sessions", ["api_key_id"])

    op.create_table(
        "workspace_memberships",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="viewer"),
        sa.Column("invited_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "user_id", name="uq_workspace_memberships_tenant_user"),
        sa.CheckConstraint("role IN ('owner', 'editor', 'viewer')", name="ck_workspace_memberships_valid_role"),
    )
    op.create_index("ix_workspace_memberships_tenant_id", "workspace_memberships", ["tenant_id"])
    op.create_index("ix_workspace_memberships_user_id", "workspace_memberships", ["user_id"])

    op.create_table(
        "team_invites",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="editor"),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("invited_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_team_invites_token_hash"),
        sa.CheckConstraint("role IN ('owner', 'editor', 'viewer')", name="ck_team_invites_valid_role"),
        sa.CheckConstraint("status IN ('pending', 'accepted', 'revoked')", name="ck_team_invites_valid_status"),
    )
    op.create_index("ix_team_invites_tenant_id", "team_invites", ["tenant_id"])
    op.create_index("ix_team_invites_tenant_email", "team_invites", ["tenant_id", "email"])

    op.create_table(
        "oidc_providers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("issuer", sa.String(512), nullable=False),
        sa.Column("client_id", sa.String(255), nullable=False),
        sa.Column("client_secret_sealed", sa.Text(), nullable=True),
        sa.Column("authorization_endpoint", sa.String(512), nullable=True),
        sa.Column("token_endpoint", sa.String(512), nullable=True),
        sa.Column("jwks_uri", sa.String(512), nullable=True),
        sa.Column("userinfo_endpoint", sa.String(512), nullable=True),
        sa.Column("scopes", sa.String(255), nullable=False, server_default="openid email profile"),
        sa.Column("allowed_domains", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("default_role", sa.String(16), nullable=False, server_default="viewer"),
        sa.Column("auto_provision", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", name="uq_oidc_providers_tenant_id"),
        sa.UniqueConstraint("slug", name="uq_oidc_providers_slug"),
        sa.CheckConstraint(
            "default_role IN ('owner', 'editor', 'viewer')", name="ck_oidc_providers_valid_default_role"
        ),
    )

    op.create_table(
        "oidc_auth_states",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("state_hash", sa.String(64), nullable=False),
        sa.Column("nonce", sa.String(128), nullable=False),
        sa.Column("code_verifier", sa.String(128), nullable=False),
        sa.Column("redirect_uri", sa.String(512), nullable=False),
        sa.Column("return_to", sa.String(512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("state_hash", name="uq_oidc_auth_states_state_hash"),
    )
    op.create_index("ix_oidc_auth_states_tenant_id", "oidc_auth_states", ["tenant_id"])

    op.create_table(
        "user_oidc_identities",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issuer", sa.String(512), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "issuer", "subject", name="uq_user_oidc_identities_tenant_iss_sub"),
    )
    op.create_index("ix_user_oidc_identities_tenant_id", "user_oidc_identities", ["tenant_id"])
    op.create_index("ix_user_oidc_identities_user_id", "user_oidc_identities", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_user_oidc_identities_user_id", table_name="user_oidc_identities")
    op.drop_index("ix_user_oidc_identities_tenant_id", table_name="user_oidc_identities")
    op.drop_table("user_oidc_identities")

    op.drop_index("ix_oidc_auth_states_tenant_id", table_name="oidc_auth_states")
    op.drop_table("oidc_auth_states")

    op.drop_table("oidc_providers")

    op.drop_index("ix_team_invites_tenant_email", table_name="team_invites")
    op.drop_index("ix_team_invites_tenant_id", table_name="team_invites")
    op.drop_table("team_invites")

    op.drop_index("ix_workspace_memberships_user_id", table_name="workspace_memberships")
    op.drop_index("ix_workspace_memberships_tenant_id", table_name="workspace_memberships")
    op.drop_table("workspace_memberships")

    op.drop_index("ix_user_sessions_api_key_id", table_name="user_sessions")
    with op.batch_alter_table("user_sessions") as batch_op:
        batch_op.drop_constraint("fk_user_sessions_api_key_id", type_="foreignkey")
        batch_op.drop_column("last_seen_at")
        batch_op.drop_column("ip_address")
        batch_op.drop_column("user_agent")
        batch_op.drop_column("auth_method")
        batch_op.drop_column("api_key_id")
        batch_op.alter_column("user_id", existing_type=sa.Uuid(), nullable=False)

    op.drop_index("ix_api_keys_user_id", table_name="api_keys")
    with op.batch_alter_table("api_keys") as batch_op:
        batch_op.drop_constraint("fk_api_keys_user_id", type_="foreignkey")
        batch_op.drop_column("role")
        batch_op.drop_column("user_id")

    op.drop_column("users", "role")
    op.drop_column("users", "display_name")
