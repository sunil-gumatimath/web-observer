"""Persist pending AI enrichment state and index recovery scans.

Revision ID: 027_ai_enrichment_recovery
Revises: 026_monitor_capabilities
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "027_ai_enrichment_recovery"
down_revision: str | None = "026_monitor_capabilities"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_change_events_ai_pending_created"


def upgrade() -> None:
    op.add_column(
        "change_events",
        sa.Column(
            "ai_enrichment_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index(
        _INDEX,
        "change_events",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("ai_enrichment_pending IS TRUE AND is_noise IS FALSE"),
        sqlite_where=sa.text("ai_enrichment_pending = 1 AND is_noise = 0"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="change_events", if_exists=True)
    op.drop_column("change_events", "ai_enrichment_pending")
