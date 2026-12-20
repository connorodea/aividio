"""Social publishing (VS-07-010): publications gain a platform (TikTok, Instagram Reels) and a post URL, and each
channel gets its own platform account with a sealed access token.

Revision ID: social_publish_01
Revises: signup_paywall_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "social_publish_01"
down_revision = "signup_paywall_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publications",
        sa.Column("platform", sa.String(32), nullable=False, server_default="youtube"),
    )
    op.add_column("publications", sa.Column("post_url", sa.String(512), nullable=True))
    op.alter_column("publications", "external_video_id", existing_type=sa.String(32), type_=sa.String(128))
    op.drop_index("uq_publications_live_intent", table_name="publications")
    op.create_index(
        "uq_publications_live_intent",
        "publications",
        ["channel_profile_id", "platform", "artifact_sha256"],
        unique=True,
        postgresql_where=sa.text("state <> 'canceled'"),
    )
    op.create_table(
        "channel_platform_accounts",
        sa.Column(
            "channel_profile_id",
            sa.Uuid(),
            sa.ForeignKey("channel_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("account_name", sa.String(64), nullable=False),
        sa.Column("account_id", sa.String(64), nullable=True),
        sa.Column("token_sealed", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("channel_profile_id", "platform"),
    )
    op.create_index("ix_channel_platform_accounts_tenant_id", "channel_platform_accounts", ["tenant_id"])


def downgrade() -> None:
    op.execute("DELETE FROM publications WHERE platform <> 'youtube'")
    op.drop_index("ix_channel_platform_accounts_tenant_id", table_name="channel_platform_accounts")
    op.drop_table("channel_platform_accounts")
    op.drop_index("uq_publications_live_intent", table_name="publications")
    op.create_index(
        "uq_publications_live_intent",
        "publications",
        ["channel_profile_id", "artifact_sha256"],
        unique=True,
        postgresql_where=sa.text("state <> 'canceled'"),
    )
    op.alter_column("publications", "external_video_id", existing_type=sa.String(128), type_=sa.String(32))
    op.drop_column("publications", "post_url")
    op.drop_column("publications", "platform")
