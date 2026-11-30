"""Add ``snapshots.parsed_value`` for pre-parsed numeric history charts.

``value_history`` previously pulled ``normalized_text`` for up to 500
snapshots and ran ``parse_monitor_value`` synchronously on every request.
Storing the parsed float once at check time lets chart loads read a compact
numeric column directly, with lazy backfill for older rows.

Revision ID: 020_add_snapshot_parsed_value
Revises: 019_index_outbox_change_event
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "020_add_snapshot_parsed_value"
down_revision: str | None = "019_index_outbox_change_event"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("snapshots", sa.Column("parsed_value", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("snapshots", "parsed_value")
