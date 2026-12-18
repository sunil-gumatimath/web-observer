"""Harden role defaults and add missing query indexes.

Revision ID: 032_defaults_and_indexes
Revises: 031_github_oauth_sessions
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "032_defaults_and_indexes"
down_revision: str | None = "031_github_oauth_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch_op:
        batch_op.alter_column(
            "role",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default="viewer",
        )

    op.create_index("ix_monitors_lease_expires_at", "monitors", ["lease_expires_at"])
    op.create_index(
        "ix_webhook_deliveries_workspace_created",
        "webhook_deliveries",
        ["workspace_id", "created_at"],
    )
    op.create_index(
        "ix_change_events_workspace_noise_read_created",
        "change_events",
        ["workspace_id", "is_noise", "is_read", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_change_events_workspace_noise_read_created", table_name="change_events")
    op.drop_index("ix_webhook_deliveries_workspace_created", table_name="webhook_deliveries")
    op.drop_index("ix_monitors_lease_expires_at", table_name="monitors")

    with op.batch_alter_table("api_keys") as batch_op:
        batch_op.alter_column(
            "role",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default="admin",
        )
