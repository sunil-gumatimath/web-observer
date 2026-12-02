"""Add missing FK and created_at indexes on high-volume and user-referenced tables.

Revision ID: 025_fk_and_created_at_indexes
Revises: 024_api_key_role
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "025_fk_and_created_at_indexes"
down_revision: str | None = "024_api_key_role"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_notification_outbox_workspace_id", "notification_outbox", ["workspace_id"]),
    ("ix_notification_outbox_channel_id", "notification_outbox", ["channel_id"]),
    ("ix_notification_deliveries_outbox_id", "notification_deliveries", ["outbox_id"]),
    ("ix_notification_deliveries_channel_id", "notification_deliveries", ["channel_id"]),
    ("ix_api_keys_created_by_user_id", "api_keys", ["created_by_user_id"]),
    ("ix_audit_logs_actor_user_id", "audit_logs", ["actor_user_id"]),
    ("ix_share_links_created_by_user_id", "share_links", ["created_by_user_id"]),
    ("ix_workspace_invites_created_by_user_id", "workspace_invites", ["created_by_user_id"]),
    ("ix_monitor_runs_created_at", "monitor_runs", ["created_at"]),
    ("ix_change_events_created_at", "change_events", ["created_at"]),
)


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols, unique=False, if_not_exists=True)


def downgrade() -> None:
    for name, table, _cols in reversed(_INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
