"""Add run check-quota reservation flag and AI enrichment claim timestamp.

Revision ID: 028_quota_reserved_and_ai_claim
Revises: 027_ai_enrichment_recovery
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "028_quota_reserved_and_ai_claim"
down_revision: str | None = "027_ai_enrichment_recovery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "monitor_runs",
        sa.Column(
            "quota_reserved",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "change_events",
        sa.Column(
            "ai_enrichment_claimed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("change_events", "ai_enrichment_claimed_at")
    op.drop_column("monitor_runs", "quota_reserved")
