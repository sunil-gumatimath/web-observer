"""Drop the retired Stripe billing columns from workspaces.

Billing was removed (the plan catalog is read-only and no code path reads or
writes these columns), so they only widened the schema and the migration
surface. Reversible: both columns are nullable and were never populated by
current code.

Revision ID: 034_drop_stripe_columns
Revises: 033_normalize_user_emails
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "034_drop_stripe_columns"
down_revision: str | None = "033_normalize_user_emails"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("workspaces") as batch_op:
        batch_op.drop_column("stripe_customer_id")
        batch_op.drop_column("stripe_subscription_id")


def downgrade() -> None:
    with op.batch_alter_table("workspaces") as batch_op:
        batch_op.add_column(sa.Column("stripe_customer_id", sa.String(length=255), nullable=True))
        batch_op.add_column(
            sa.Column("stripe_subscription_id", sa.String(length=255), nullable=True)
        )
