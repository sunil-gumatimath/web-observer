"""Deduplicate and uniquely constrain notification_channels(workspace_id, type, address).

Revision ID: 029_notification_channel_unique
Revises: 028_quota_reserved_and_ai_claim
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "029_notification_channel_unique"
down_revision: str | None = "028_quota_reserved_and_ai_claim"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT_NAME = "uq_notification_channel_ws_type_addr"


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, workspace_id, type, address, enabled, created_at "
            "FROM notification_channels "
            "ORDER BY workspace_id, type, address, enabled DESC, created_at ASC, id ASC"
        )
    ).fetchall()
    kept: dict[tuple[str, str, str], object] = {}
    duplicates: list[tuple[object, object]] = []
    for row in rows:
        key = (str(row[1]), str(row[2]), str(row[3]))
        if key not in kept:
            kept[key] = row[0]
        else:
            duplicates.append((row[0], kept[key]))

    for dup_id, keep_id in duplicates:
        conn.execute(
            sa.text(
                "UPDATE notification_outbox SET channel_id = :keep_id WHERE channel_id = :dup_id"
            ),
            {"keep_id": keep_id, "dup_id": dup_id},
        )
        conn.execute(
            sa.text(
                "UPDATE notification_deliveries SET channel_id = :keep_id WHERE channel_id = :dup_id"
            ),
            {"keep_id": keep_id, "dup_id": dup_id},
        )
        conn.execute(
            sa.text("DELETE FROM notification_channels WHERE id = :dup_id"),
            {"dup_id": dup_id},
        )

    op.create_unique_constraint(
        _CONSTRAINT_NAME,
        "notification_channels",
        ["workspace_id", "type", "address"],
    )


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT_NAME, "notification_channels", type_="unique")
