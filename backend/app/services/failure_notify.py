"""Notify users after consecutive monitor failures."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Monitor, NotificationChannel, NotificationOutbox, Workspace
from app.models.entities import OutboxStatus

logger = logging.getLogger(__name__)

# How many recent monitor_failure outbox rows the cooldown probe inspects. The
# idempotency-key prefix already scopes these to one monitor, so a handful is
# always enough to find the most recent notice.
_COOLDOWN_PROBE_ROWS = 5


def record_run_outcome(
    db: Session,
    *,
    monitor: Monitor,
    succeeded: bool,
    error_code: str | None = None,
    error_message: str | None = None,
) -> list[uuid.UUID]:
    """Update consecutive_failures; enqueue failure notifications when threshold hit.

    Returns outbox IDs to deliver.
    """
    settings = get_settings()
    outbox_ids: list[uuid.UUID] = []

    if succeeded:
        monitor.consecutive_failures = 0
        return outbox_ids

    get_bind = getattr(db, "get_bind", None)
    if (
        callable(get_bind)
        and getattr(getattr(get_bind(), "dialect", None), "name", None) == "postgresql"
    ):
        locked = db.scalar(select(Monitor).where(Monitor.id == monitor.id).with_for_update())
        if locked is not None:
            monitor = locked

    monitor.consecutive_failures = int(monitor.consecutive_failures or 0) + 1
    threshold = settings.consecutive_failure_notify_threshold
    if monitor.consecutive_failures < threshold:
        # Not yet at the threshold.  Use >= (not exact ==) so a count that jumps
        # past the threshold — e.g. when the reaper marks several stuck runs
        # failed — still fires instead of being silently skipped.  Since
        # record_run_outcome is called exactly once per failed run, the count
        # increments by one per call and the per-count idempotency_key below
        # prevents duplicate notifications for any given count.
        return outbox_ids

    cooldown_minutes = int(getattr(settings, "failure_notify_cooldown_minutes", 0) or 0)
    if cooldown_minutes > 0 and _sent_within(db, monitor, minutes=cooldown_minutes):
        # The failure count still advances; only the outbound notice is
        # suppressed so a flapping monitor doesn't flood every channel.
        logger.info(
            "failure_notification_cooled_down monitor_id=%s failures=%s",
            monitor.id,
            monitor.consecutive_failures,
        )
        return outbox_ids

    from app.services.usage import (
        QuotaExceeded,
        assert_can_use_notifications,
        try_reserve_notification_slot,
    )

    try:
        workspace = db.get(Workspace, monitor.workspace_id)
        assert_can_use_notifications(db, workspace)
    except QuotaExceeded as exc:
        logger.warning(
            "failure_notification_quota_exceeded monitor_id=%s error=%s", monitor.id, exc
        )
        return outbox_ids

    channels = db.scalars(
        select(NotificationChannel).where(
            NotificationChannel.workspace_id == monitor.workspace_id,
            NotificationChannel.enabled.is_(True),
        )
    ).all()

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    dialect_name = getattr(getattr(db.get_bind(), "dialect", None), "name", None)
    dialect_insert = sqlite_insert if dialect_name == "sqlite" else pg_insert

    for channel in channels:
        idem = f"failure:{monitor.id}:count:{monitor.consecutive_failures}:channel:{channel.id}"
        stmt = (
            dialect_insert(NotificationOutbox)
            .values(
                id=uuid.uuid4(),
                workspace_id=monitor.workspace_id,
                change_event_id=None,
                channel_id=channel.id,
                payload={
                    "kind": "monitor_failure",
                    "monitor_id": str(monitor.id),
                    "monitor_name": monitor.name,
                    "url": monitor.url,
                    "summary": (
                        f"Monitor failed {monitor.consecutive_failures} times in a row"
                        + (f" ({error_code})" if error_code else "")
                    ),
                    "diff": (error_message or "")[:500],
                    "to": channel.address,
                    "_quota_reserved": True,
                },
                status=OutboxStatus.PENDING.value,
                idempotency_key=idem,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(NotificationOutbox.id)
        )
        try:
            with db.begin_nested():
                # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
                inserted_id = db.execute(stmt).scalar_one_or_none()
                if inserted_id is None:
                    continue
                if not try_reserve_notification_slot(db, workspace or monitor.workspace_id):
                    raise QuotaExceeded("Daily notification quota exceeded")
        except QuotaExceeded:
            logger.warning(
                "failure_notification_quota_exceeded monitor_id=%s channel_id=%s",
                monitor.id,
                channel.id,
            )
            break
        outbox_ids.append(inserted_id)
        logger.info(
            "failure_notification_enqueued monitor_id=%s channel=%s",
            monitor.id,
            channel.id,
        )

    return outbox_ids


def _sent_within(db: Session, monitor: Monitor, *, minutes: int) -> bool:
    """True when a monitor_failure notice went out for this monitor recently.

    The idempotency-key prefix scopes the lookup to this monitor without a
    JSONB-specific query (works on SQLite in unit tests too); the payload kind
    is checked in Python so an unrelated outbox row can never trigger the
    cooldown.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=minutes)
    # Every row matching the failure:{monitor_id}:count: prefix is, by
    # construction, a monitor_failure notice for this monitor, so the most
    # recent row answers the question. A small bounded scan keeps this cheap
    # on the hot failure path (the payload-kind check below is kept as a
    # defensive guard, not because unrelated rows are expected here).
    rows = db.scalars(
        select(NotificationOutbox)
        .where(
            NotificationOutbox.workspace_id == monitor.workspace_id,
            NotificationOutbox.idempotency_key.startswith(f"failure:{monitor.id}:count:"),
            NotificationOutbox.status != OutboxStatus.FAILED.value,
        )
        .order_by(NotificationOutbox.created_at.desc())
        .limit(_COOLDOWN_PROBE_ROWS)
    ).all()
    for row in rows:
        payload = row.payload or {}
        if payload.get("kind") != "monitor_failure":
            continue
        created = row.created_at
        if created is None:
            continue
        # SQLite stores naive timestamps; normalize both sides to UTC.
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if created.astimezone(UTC) >= cutoff:
            return True
    return False
