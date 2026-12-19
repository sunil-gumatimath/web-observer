"""Normalize user emails for case-insensitive OAuth linking (#179).

Rows whose lowercased email would collide with another user are left
untouched; resolve those by hand (the relink endpoint) before rerunning.

Revision ID: 033_normalize_user_emails
Revises: 032_defaults_and_indexes
Create Date: 2026-12-19
"""

from collections.abc import Sequence

from alembic import op

revision: str = "033_normalize_user_emails"
down_revision: str | None = "032_defaults_and_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Rows whose lowercased email would collide with another user are skipped.
NORMALIZE_EMAILS_SQL = """
UPDATE users SET email = lower(email)
WHERE email <> lower(email)
  AND NOT EXISTS (
    SELECT 1 FROM users AS other
    WHERE other.id <> users.id AND lower(other.email) = lower(users.email)
  )
"""


def upgrade() -> None:
    op.execute(NORMALIZE_EMAILS_SQL)


def downgrade() -> None:
    # Original casing is not recoverable; lowercasing is harmless.
    pass
