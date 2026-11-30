"""Index ``notification_outbox.change_event_id``.

Deleting a change event — retention once past ``change_event_retention_days``,
or a monitor/workspace cascade — makes PostgreSQL apply ``ON DELETE SET NULL``
to every outbox row that points at it. With no index on the referencing column
that action is a sequential scan of the whole outbox for each deleted event, so
the retention pass got slower the more notification history a workspace had.

Revision ID: 019_index_outbox_change_event
Revises: 018_normalize_plain_http_js
Create Date: 2026-11-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "019_index_outbox_change_event"
down_revision: str | None = "018_normalize_plain_http_js"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_notification_outbox_change_event_id"


def upgrade() -> None:
    op.create_index(
        _INDEX,
        "notification_outbox",
        ["change_event_id"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="notification_outbox", if_exists=True)
