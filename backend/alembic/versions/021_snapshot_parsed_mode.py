"""Track parsing mode for ``snapshots.parsed_value`` to support mode edits and unparseable rows.

Snapshots whose text contains no finite number (e.g., out-of-stock or error
pages) leave ``parsed_value`` as ``NULL``. Recording ``parsed_value_mode``
at ingest and lazy backfill prevents ``value_history`` from re-parsing
unparseable rows on every request while still re-parsing when a monitor
switches between chartable modes (e.g., ``json_field`` <-> ``product_price``).

Revision ID: 021_snapshot_parsed_mode
Revises: 020_add_snapshot_parsed_value
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "021_snapshot_parsed_mode"
down_revision: str | None = "020_add_snapshot_parsed_value"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "snapshots",
        sa.Column("parsed_value_mode", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("snapshots", "parsed_value_mode")
