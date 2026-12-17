"""Backfill legacy share links with a null expiry and make expiry required.

Revision ID: 030_expire_legacy_share_links
Revises: 029_notification_channel_unique
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "030_expire_legacy_share_links"
down_revision: str | None = "029_notification_channel_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE share_links "
            "SET expires_at = COALESCE(created_at, CURRENT_TIMESTAMP) "
            "WHERE expires_at IS NULL"
        )
    )
    with op.batch_alter_table("share_links") as batch_op:
        batch_op.alter_column(
            "expires_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("share_links") as batch_op:
        batch_op.alter_column(
            "expires_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=True,
        )
