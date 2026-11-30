"""Track checked status for ``snapshots.parsed_value`` to avoid re-parsing unparseable rows.

Snapshots whose text contains no finite number (e.g., out-of-stock or error
pages) leave ``parsed_value`` as ``NULL``. Recording ``parsed_value_checked``
at ingest and lazy backfill ensures ``value_history`` does not re-read and
re-parse those rows on every subsequent chart load.

Revision ID: 021_add_snapshot_parsed_value_checked
Revises: 020_add_snapshot_parsed_value
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "021_add_snapshot_parsed_value_checked"
down_revision: str | None = "020_add_snapshot_parsed_value"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "snapshots",
        sa.Column(
            "parsed_value_checked",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("snapshots", "parsed_value_checked")
