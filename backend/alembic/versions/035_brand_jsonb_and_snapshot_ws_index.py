"""Convert monitors.brand to JSONB and add snapshots(workspace_id) index.

Closes two schema-drift exceptions tracked in ``test_schema_drift.py``:
- ``monitors.brand`` was created as ``JSON`` while the ORM maps ``JSONB``.
- ``snapshots.workspace_id`` carries ``index=True`` in the ORM without an
  explicit index in earlier migrations.

Revision ID: 035_brand_jsonb_snapshot_ws_idx
Revises: 034_drop_stripe_columns
Create Date: 2026-12-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "035_brand_jsonb_snapshot_ws_idx"
down_revision: str | None = "034_drop_stripe_columns"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "monitors",
            "brand",
            existing_type=sa.JSON(),
            type_=postgresql.JSONB(),
            postgresql_using="brand::jsonb",
        )
    existing_indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes("snapshots")}
    if "ix_snapshots_workspace_id" not in existing_indexes:
        op.create_index("ix_snapshots_workspace_id", "snapshots", ["workspace_id"])


def downgrade() -> None:
    bind = op.get_bind()
    existing_indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes("snapshots")}
    if "ix_snapshots_workspace_id" in existing_indexes:
        op.drop_index("ix_snapshots_workspace_id", table_name="snapshots")
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "monitors",
            "brand",
            existing_type=postgresql.JSONB(),
            type_=sa.JSON(),
            postgresql_using="brand::json",
        )
