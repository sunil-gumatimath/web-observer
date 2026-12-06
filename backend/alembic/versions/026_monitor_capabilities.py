"""Add Tier 1 & Tier 2 monitor capabilities: wait_selector and HTTP request config.

Revision ID: 026_monitor_capabilities
Revises: 025_fk_and_created_at_indexes
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision: str = "026_monitor_capabilities"
down_revision: str | None = "025_fk_and_created_at_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    mon_cols = _columns(bind, "monitors")

    additions: tuple[tuple[str, sa.Column[object]], ...] = (
        ("wait_selector", sa.Column("wait_selector", sa.Text(), nullable=True)),
        (
            "http_method",
            sa.Column(
                "http_method",
                sa.String(length=16),
                nullable=False,
                server_default="GET",
            ),
        ),
        (
            "request_headers_ciphertext",
            sa.Column("request_headers_ciphertext", sa.Text(), nullable=True),
        ),
        ("request_body", sa.Column("request_body", sa.Text(), nullable=True)),
    )
    for name, column in additions:
        if name not in mon_cols:
            op.add_column("monitors", column)


def downgrade() -> None:
    bind = op.get_bind()
    mon_cols = _columns(bind, "monitors")
    for name in (
        "request_body",
        "request_headers_ciphertext",
        "http_method",
        "wait_selector",
    ):
        if name in mon_cols:
            op.drop_column("monitors", name)
