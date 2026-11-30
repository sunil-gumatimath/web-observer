"""Clear ``js_required`` on the modes that are fetched over plain HTTP.

``PLAIN_HTTP_MODES`` — site_links, rss_feed, readme, security_scan, html_meta —
are fetched over plain HTTP by their own workers; Playwright would snapshot the
wrong content for them, so the API rejects the combination. A row written
before that guard existed can still carry ``js_required = true``, which made the
scheduler route it to the browser queue only for the browser worker to bounce
it straight back to the HTTP worker — a wasted round trip, and a browser-quota
reservation attempt, on every run.

Queue routing now derives from the mode (``app.models.entities.needs_browser``)
rather than the flag, so the churn is gone either way; this migration makes the
stored flag agree, so the API and the UI stop reporting a JS requirement that
cannot take effect.

Revision ID: 018_normalize_plain_http_js
Revises: 017_workspace_created_indexes
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "018_normalize_plain_http_js"
down_revision: str | None = "017_workspace_created_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Inlined on purpose: a migration must describe the data as it was at this
# point in history, not follow a constant that may gain a mode later.
_PLAIN_HTTP_MODES = ("site_links", "rss_feed", "readme", "security_scan", "html_meta")


def upgrade() -> None:
    # One statement per mode keeps the parameter binding trivial and works in
    # both online and offline (`--sql`) runs.
    for mode in _PLAIN_HTTP_MODES:
        op.execute(
            sa.text(
                "UPDATE monitors SET js_required = false "
                "WHERE js_required = true AND mode = :mode"
            ).bindparams(mode=mode)
        )


def downgrade() -> None:
    # Nothing to restore: the previous value was meaningless for these modes and
    # which rows carried it is not recoverable after the fact.
    pass
