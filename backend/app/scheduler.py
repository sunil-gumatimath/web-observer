"""PostgreSQL-driven scheduler.

Polls due monitors, claims with lease, creates idempotent runs, enqueues Dramatiq jobs.
"""

from __future__ import annotations

import logging
import random
import signal
import time
import uuid
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import SessionLocal
from app.models import Monitor, MonitorRun
from app.models.entities import RunStatus, needs_browser
from app.services.run_reaper import reap_stuck_runs
from app.services.usage import release_check_slot, try_reserve_check_slot
from app.services.webhooks import reap_stuck_webhook_deliveries
from app.workers.ai_enrich import recover_stale_ai_enrichments
from app.workers.broker import redis_broker  # noqa: F401
from app.workers.enqueue import enqueue_check
from app.workers.notifications import reap_stuck_outbox_messages

settings = get_settings()
logging.basicConfig(level=settings.log_level)
logger = logging.getLogger("scheduler")

_running = True
_INSTANCE_ID = f"scheduler-{uuid.uuid4().hex[:10]}"


class _QuotaLimitReached(Exception):
    pass


def _handle_signal(signum: int, _frame: object) -> None:
    global _running
    logger.info("shutdown_signal signum=%s", signum)
    _running = False


def _resolve_timezone(tz_name: str | None) -> tzinfo:
    name = (tz_name or "").strip()
    if not name or name.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        logger.warning("unknown_monitor_timezone timezone=%s fallback=UTC", name)
        return UTC


_MAX_INTERVAL_MINUTES = 525_600  # 1 year; prevents timedelta OverflowError


def _clamp_interval_minutes(interval_minutes: int | None) -> int:
    return min(max(int(interval_minutes or 60), 1), _MAX_INTERVAL_MINUTES)


def _claim_slot(now: datetime, interval_minutes: int, timezone: str | None = None) -> datetime:
    """Truncate *now* down to the monitor's schedule grid in *timezone*.

    A retry/double-claim minutes later lands on the same slot, so the
    idempotency key derived from it is stable across duplicate claims.

    Sub-daily grids measure elapsed *UTC* seconds since local midnight so
    both occurrences of a repeated DST fall-back hour produce distinct UTC
    slots (and distinct idempotency keys) rather than colliding on ``fold=0``.
    """
    tz = _resolve_timezone(timezone)
    interval_seconds = _clamp_interval_minutes(interval_minutes) * 60
    if tz is UTC:
        epoch = int(now.timestamp())
        return datetime.fromtimestamp(epoch - (epoch % interval_seconds), tz=UTC)
    local_now = now.astimezone(tz)
    if interval_seconds <= 86_400:
        local_midnight_utc = local_now.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).astimezone(UTC)
        if interval_seconds == 86_400:
            return local_midnight_utc
        elapsed_utc = max(int((now - local_midnight_utc).total_seconds()), 0)
        return local_midnight_utc + timedelta(
            seconds=elapsed_utc - (elapsed_utc % interval_seconds)
        )
    wall_epoch = int(now.timestamp()) + int((local_now.utcoffset() or timedelta(0)).total_seconds())
    slot_wall = datetime(1970, 1, 1) + timedelta(
        seconds=wall_epoch - (wall_epoch % interval_seconds)
    )
    slot_utc = slot_wall.replace(tzinfo=tz).astimezone(UTC)
    while slot_utc > now:
        slot_wall -= timedelta(seconds=interval_seconds)
        slot_utc = slot_wall.replace(tzinfo=tz).astimezone(UTC)
    return slot_utc


def _next_run_for_slot(
    now: datetime, interval_minutes: int, timezone: str | None = None
) -> datetime:
    """Return the next schedule boundary after *now* in *timezone* (as UTC)."""
    minutes = _clamp_interval_minutes(interval_minutes)
    tz = _resolve_timezone(timezone)
    slot = _claim_slot(now, minutes, timezone=timezone)
    if tz is not UTC and minutes >= 1440 and minutes % 1440 == 0:
        days = minutes // 1440
        local_slot = slot.astimezone(tz)
        candidate = (
            (local_slot.replace(tzinfo=None) + timedelta(days=days))
            .replace(tzinfo=tz)
            .astimezone(UTC)
        )
        while candidate <= now:
            local_cand = candidate.astimezone(tz)
            candidate = (
                (local_cand.replace(tzinfo=None) + timedelta(days=days))
                .replace(tzinfo=tz)
                .astimezone(UTC)
            )
        return candidate
    step = timedelta(minutes=minutes)
    candidate = slot + step
    if tz is not UTC and minutes < 1440:
        local_slot = slot.astimezone(tz)
        next_midnight = (
            (
                local_slot.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=1)
            )
            .replace(tzinfo=tz)
            .astimezone(UTC)
        )
        candidate = min(candidate, next_midnight)
    while candidate <= now:
        candidate += step
    return candidate


def claim_due_monitors(limit: int) -> list[tuple[uuid.UUID, bool]]:
    """Return list of (run_id, js_required)."""
    now = datetime.now(UTC)
    lease_until = now + timedelta(seconds=60)

    with SessionLocal() as db:
        due = db.scalars(
            select(Monitor)
            .where(
                Monitor.enabled.is_(True),
                Monitor.next_run_at <= now,
                or_(
                    Monitor.lease_expires_at.is_(None),
                    Monitor.lease_expires_at < now,
                    Monitor.lease_owner == _INSTANCE_ID,
                ),
            )
            .order_by(Monitor.next_run_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()

        due_ids = [m.id for m in due]
        use_batch = isinstance(db, Session)
        active_monitor_ids: set[uuid.UUID] = set()
        existing_idem_keys: set[str] = set()
        if use_batch and due_ids:
            active_monitor_ids = set(
                db.scalars(
                    select(MonitorRun.monitor_id).where(
                        MonitorRun.monitor_id.in_(due_ids),
                        MonitorRun.status.in_(
                            [
                                RunStatus.SCHEDULED.value,
                                RunStatus.QUEUED.value,
                                RunStatus.RUNNING.value,
                            ]
                        ),
                    )
                ).all()
            )
            candidate_keys = [
                f"{m.id}:{int(_claim_slot(now, m.schedule_interval_minutes, timezone=getattr(m, 'timezone', None) or 'UTC').timestamp())}"
                for m in due
                if m.id not in active_monitor_ids
            ]
            if candidate_keys:
                existing_idem_keys = set(
                    db.scalars(
                        select(MonitorRun.idempotency_key).where(
                            MonitorRun.idempotency_key.in_(candidate_keys)
                        )
                    ).all()
                )

        claimed: list[tuple[uuid.UUID, bool]] = []
        # Deterministic workspace order avoids usage_counters deadlocks when
        # concurrent schedulers claim interleaved monitors across workspaces.
        due = sorted(due, key=lambda m: (str(m.workspace_id), m.id))
        for monitor in due:
            # Skip if an active run already exists
            if use_batch:
                has_active = monitor.id in active_monitor_ids
            else:
                has_active = (
                    db.scalar(
                        select(MonitorRun.id)
                        .where(
                            MonitorRun.monitor_id == monitor.id,
                            MonitorRun.status.in_(
                                [
                                    RunStatus.SCHEDULED.value,
                                    RunStatus.QUEUED.value,
                                    RunStatus.RUNNING.value,
                                ]
                            ),
                        )
                        .limit(1)
                    )
                    is not None
                )
            if has_active:
                # Push next_run slightly to avoid tight loop and release lease immediately
                monitor.next_run_at = now + timedelta(seconds=30)
                monitor.lease_owner = None
                monitor.lease_expires_at = None
                continue

            jitter = random.randint(0, settings.scheduler_jitter_seconds)
            tz_name = getattr(monitor, "timezone", None) or "UTC"

            # Deterministic per (monitor, scheduled slot): a retry or a second
            # scheduler instance claiming the same slot reuses this key, so the
            # uq_monitor_run_idempotency constraint (plus the in-transaction
            # existence check below) collapses duplicates into ONE queued run.
            slot = _claim_slot(now, monitor.schedule_interval_minutes, timezone=tz_name)
            idempotency_key = f"{monitor.id}:{int(slot.timestamp())}"
            if use_batch:
                is_duplicate = idempotency_key in existing_idem_keys
            else:
                is_duplicate = (
                    db.scalar(
                        select(MonitorRun.id)
                        .where(MonitorRun.idempotency_key == idempotency_key)
                        .limit(1)
                    )
                    is not None
                )
            if is_duplicate:
                monitor.lease_owner = _INSTANCE_ID
                monitor.lease_expires_at = lease_until
                monitor.next_run_at = _next_run_for_slot(
                    now, monitor.schedule_interval_minutes, timezone=tz_name
                ) + timedelta(seconds=jitter)
                logger.info(
                    "duplicate_claim_skipped monitor_id=%s slot=%s",
                    monitor.id,
                    slot.isoformat(),
                )
                continue
            run = MonitorRun(
                monitor_id=monitor.id,
                workspace_id=monitor.workspace_id,
                config_version=monitor.config_version,
                idempotency_key=idempotency_key,
                scheduled_at=now,
                queued_at=now,
                status=RunStatus.QUEUED.value,
                attempt=1,
                quota_reserved=True,
            )
            quota_rejected = False
            try:
                # Savepoint: reserve check quota atomically alongside the run
                # insert so concurrent batches or remaining monitors in the same
                # batch cannot overshoot the daily limit, and two schedulers
                # racing on the unique idempotency key roll back cleanly.
                with db.begin_nested():
                    db.add(run)
                    db.flush()
                    if not try_reserve_check_slot(db, monitor.workspace_id):
                        quota_rejected = True
                        raise _QuotaLimitReached()
            except _QuotaLimitReached:
                pass
            except IntegrityError:
                logger.info(
                    "duplicate_claim_race_skipped monitor_id=%s slot=%s",
                    monitor.id,
                    slot.isoformat(),
                )
                continue
            if quota_rejected:
                logger.warning(
                    "quota_exceeded workspace_id=%s monitor_id=%s",
                    monitor.workspace_id,
                    monitor.id,
                )
                monitor.next_run_at = now + timedelta(hours=1)
                monitor.lease_owner = None
                monitor.lease_expires_at = None
                continue
            monitor.lease_owner = _INSTANCE_ID
            monitor.lease_expires_at = lease_until
            monitor.next_run_at = _next_run_for_slot(
                now, monitor.schedule_interval_minutes, timezone=tz_name
            ) + timedelta(seconds=jitter)
            browser_required = needs_browser(monitor)
            claimed.append((run.id, browser_required))
            logger.info(
                "enqueued monitor_id=%s run_id=%s browser=%s next_run_at=%s",
                monitor.id,
                run.id,
                browser_required,
                monitor.next_run_at.isoformat(),
            )

        db.commit()
        return claimed


def release_expired_logic() -> None:
    """Clear stale leases (recovery aid)."""
    now = datetime.now(UTC)
    with SessionLocal() as db:
        db.execute(
            update(Monitor)
            .where(
                and_(
                    Monitor.lease_expires_at.is_not(None),
                    Monitor.lease_expires_at < now,
                )
            )
            .values(lease_owner=None, lease_expires_at=None)
        )
        db.commit()


def _cancel_failed_enqueue(run_id: uuid.UUID, exc: Exception) -> None:
    """Mark a run cancelled when the broker rejects it so the reaper does not
    count an infrastructure outage as a monitor failure or emit a false alert."""
    now = datetime.now(UTC)
    try:
        with SessionLocal() as db:
            run = db.get(MonitorRun, run_id)
            if run is None or run.status != RunStatus.QUEUED.value:
                return
            run.status = RunStatus.CANCELLED.value
            run.error_code = "enqueue_failed"
            run.error_message = str(exc)[:500]
            run.finished_at = now
            # Free the slot idempotency key so the next scheduler pass retries
            # the same slot instead of skipping the entire interval.
            run.idempotency_key = f"enqueue_failed:{run.id}"
            if getattr(run, "quota_reserved", False):
                reserved_at = (
                    getattr(run, "queued_at", None)
                    or getattr(run, "scheduled_at", None)
                    or getattr(run, "created_at", None)
                )
                release_check_slot(db, run.workspace_id, reserved_at=reserved_at)
                run.quota_reserved = False
            monitor = db.get(Monitor, run.monitor_id)
            if monitor is not None:
                monitor.next_run_at = now + timedelta(seconds=30)
                monitor.lease_owner = None
                monitor.lease_expires_at = None
            db.commit()
    except Exception as db_exc:  # noqa: BLE001
        logger.warning("scheduler_enqueue_cancel_failed run_id=%s error=%s", run_id, db_exc)


def _enqueue_batch(jobs: list[tuple[uuid.UUID, bool]]) -> None:
    """Best-effort enqueue per job; cancel stranded runs on broker failure so the
    reaper does not count an infrastructure outage as a monitor failure."""
    for run_id, browser_required in jobs:
        try:
            enqueue_check(str(run_id), needs_browser=browser_required)
        except Exception as exc:  # noqa: BLE001 - isolate broker failures per job
            logger.warning("scheduler_enqueue_failed run_id=%s error=%s", run_id, exc)
            _cancel_failed_enqueue(run_id, exc)


def run_once() -> int:
    """Single pass: release leases, reap stuck, claim due, enqueue. Returns jobs claimed."""
    release_expired_logic()
    with SessionLocal() as db:
        for name, fn, msg in (
            ("reap_stuck_runs", reap_stuck_runs, "reaped_stuck_runs count=%d"),
            (
                "reap_stuck_outbox_messages",
                reap_stuck_outbox_messages,
                "reaped_stuck_outbox count=%d",
            ),
            (
                "reap_stuck_webhook_deliveries",
                reap_stuck_webhook_deliveries,
                "reaped_stuck_webhooks count=%d",
            ),
            (
                "recover_stale_ai_enrichments",
                recover_stale_ai_enrichments,
                "recovered_stale_ai_enrichments count=%d",
            ),
        ):
            try:
                count = fn(db)
                if count:
                    logger.warning(msg, count)
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.exception("scheduler_reaper_failed reaper=%s", name)
    jobs = claim_due_monitors(settings.scheduler_batch_size)
    _enqueue_batch(jobs)
    return len(jobs)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="single pass then exit (cron/one-shot)")
    args = parser.parse_args()

    if args.once:
        n = run_once()
        logger.info("scheduler_once done jobs=%s", n)
        return

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    logger.info("scheduler_started instance=%s", _INSTANCE_ID)

    while _running:
        try:
            run_once()
        except Exception:  # noqa: BLE001
            logger.exception("scheduler_loop_error")
        time.sleep(settings.scheduler_poll_seconds)

    logger.info("scheduler_stopped")


if __name__ == "__main__":
    main()
