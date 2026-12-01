"""Add api_keys.role for least-privilege API keys.

Introduces a per-key workspace RBAC role so an integration key no longer has to
be admin-equivalent. Existing rows are backfilled to ``admin`` to preserve the
historical behavior (every key previously authenticated as ``role_hint="admin"``);
new keys default to ``viewer`` and must opt into ``admin`` explicitly.

Revision ID: 024_api_key_role
Revises: 023_reconcile_model_drift
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "024_api_key_role"
down_revision: str | None = "023_reconcile_model_drift"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "api_keys",
        sa.Column("role", sa.String(length=32), nullable=False, server_default="admin"),
    )
    # Backfill is a no-op for rows created by add_column above (server_default
    # already set them), but keeps the intent explicit for SQLite batch modes.
    op.execute("UPDATE api_keys SET role = 'admin' WHERE role IS NULL OR role = ''")


def downgrade() -> None:
    op.drop_column("api_keys", "role")
