"""Replace Clerk user ID with GitHub OAuth columns and add user_sessions.

Revision ID: 031_github_oauth_sessions
Revises: 030_expire_legacy_share_links
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "031_github_oauth_sessions"
down_revision: str | None = "030_expire_legacy_share_links"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("github_user_id", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("github_login", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("avatar_url", sa.String(length=500), nullable=True))
        batch_op.create_unique_constraint("uq_users_github_user_id", ["github_user_id"])
        batch_op.drop_column("clerk_user_id")

    op.create_table(
        "user_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(length=128), nullable=False, unique=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
    op.create_index("ix_user_sessions_expires_at", "user_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_user_sessions_expires_at", table_name="user_sessions")
    op.drop_index("ix_user_sessions_user_id", table_name="user_sessions")
    op.drop_table("user_sessions")

    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("clerk_user_id", sa.String(length=255), nullable=True))
        batch_op.create_unique_constraint("users_clerk_user_id_key", ["clerk_user_id"])
        batch_op.drop_constraint("uq_users_github_user_id", type_="unique")
        batch_op.drop_column("avatar_url")
        batch_op.drop_column("github_login")
        batch_op.drop_column("github_user_id")
