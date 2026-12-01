"""Reconcile model/database drift left behind by ``create_all``.

Three gaps that ``alembic check`` surfaced once the schema reached head:

* ``share_links`` and ``workspace_invites`` declare ``index=True`` on their
  foreign-key columns, but those indexes were never materialized. The tables
  predate the index declarations and ``create_all`` only builds indexes when it
  first creates a table, so no later migration back-filled them.
* ``domain_guard_state`` is a leftover from the pre-Redis domain guard. The
  current implementation keeps rate-limit / circuit-breaker counters in Redis,
  the table is referenced nowhere in the code, and it holds no rows.
* ``notification_channels.address`` is ``TEXT`` in the database but
  ``String(320)`` on the model. Postgres treats them identically, so this is
  normalization rather than a behavioral fix.

Revision ID: 023_reconcile_model_drift
Revises: 022_missing_fk_and_query_indexes
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "023_reconcile_model_drift"
down_revision: str | None = "022_missing_fk_and_query_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_share_links_monitor_id", "share_links", ["monitor_id"], if_not_exists=True)
    op.create_index(
        "ix_share_links_workspace_id", "share_links", ["workspace_id"], if_not_exists=True
    )
    op.create_index(
        "ix_workspace_invites_workspace_id",
        "workspace_invites",
        ["workspace_id"],
        if_not_exists=True,
    )

    op.alter_column(
        "notification_channels",
        "address",
        existing_type=sa.Text(),
        type_=sa.String(length=320),
        existing_nullable=False,
    )

    op.drop_table("domain_guard_state", if_exists=True)


def downgrade() -> None:
    op.create_table(
        "domain_guard_state",
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("window_start", sa.BigInteger(), nullable=False),
        sa.Column("window_count", sa.Integer(), nullable=False),
        sa.Column("concurrency", sa.Integer(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("circuit_open_until", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("domain"),
    )

    op.alter_column(
        "notification_channels",
        "address",
        existing_type=sa.String(length=320),
        type_=sa.Text(),
        existing_nullable=False,
    )

    op.drop_index(
        "ix_workspace_invites_workspace_id", table_name="workspace_invites", if_exists=True
    )
    op.drop_index("ix_share_links_workspace_id", table_name="share_links", if_exists=True)
    op.drop_index("ix_share_links_monitor_id", table_name="share_links", if_exists=True)
