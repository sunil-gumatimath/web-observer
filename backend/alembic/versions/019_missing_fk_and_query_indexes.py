"""Add missing FK and query indexes on high-volume tables.

Revision ID: 019_missing_fk_and_query_indexes
Revises: 018_normalize_plain_http_js
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "019_missing_fk_and_query_indexes"
down_revision: str | None = "018_normalize_plain_http_js"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_workspace_members_user_id", "workspace_members", ["user_id"])
    op.create_index("ix_monitor_runs_monitor_status", "monitor_runs", ["monitor_id", "status"])
    op.create_index("ix_monitor_runs_snapshot_id", "monitor_runs", ["snapshot_id"])
    op.create_index("ix_snapshots_monitor_created", "snapshots", ["monitor_id", "created_at"])
    op.create_index("ix_snapshots_created_at", "snapshots", ["created_at"])
    op.create_index("ix_snapshots_run_id", "snapshots", ["run_id"])
    op.create_index(
        "ix_change_events_previous_snapshot_id", "change_events", ["previous_snapshot_id"]
    )
    op.create_index("ix_change_events_new_snapshot_id", "change_events", ["new_snapshot_id"])
    op.create_index("ix_webhook_deliveries_status", "webhook_deliveries", ["status"])
    op.create_index("ix_webhook_deliveries_endpoint_id", "webhook_deliveries", ["endpoint_id"])


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_endpoint_id", table_name="webhook_deliveries")
    op.drop_index("ix_webhook_deliveries_status", table_name="webhook_deliveries")
    op.drop_index("ix_change_events_new_snapshot_id", table_name="change_events")
    op.drop_index("ix_change_events_previous_snapshot_id", table_name="change_events")
    op.drop_index("ix_snapshots_run_id", table_name="snapshots")
    op.drop_index("ix_snapshots_created_at", table_name="snapshots")
    op.drop_index("ix_snapshots_monitor_created", table_name="snapshots")
    op.drop_index("ix_monitor_runs_snapshot_id", table_name="monitor_runs")
    op.drop_index("ix_monitor_runs_monitor_status", table_name="monitor_runs")
    op.drop_index("ix_workspace_members_user_id", table_name="workspace_members")
