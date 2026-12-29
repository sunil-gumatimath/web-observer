"""Shared execution guard for monitor-run workers.

Both the HTTP and browser-check actors follow the same lifecycle:
load run → validate → domain guard → fetch → pipeline → outcome → notify.
Only the *fetch* step differs.  This module captures the shared skeleton
so each actor file becomes a thin wrapper around ``execute_monitored_run``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import Monitor, MonitorRun
from app.models.entities import RunStatus
from app.security.ssrf import SSRFError
from app.services.domain_guard import (
    DomainBlocked,
    acquire_domain_slot,
    assert_domain_allowed,
    record_domain_failure,
    record_domain_success,
    release_domain_slot,
)
from app.services.failure_notify import record_run_outcome
from app.services.fetcher import FetchError, FetchResult
from app.services.live_events import publish_monitor_event
from app.services.pipeline import apply_fetch_result
from app.workers.notifications import deliver_outbox_message

logger = logging.getLogger(__name__)

# Errors caused by the target page's HTTP/content/policy response or monitor
# config rather than transport instability. They must not trip the per-domain
# circuit breaker.
_NON_TRANSPORT_ERRORS = frozenset(
    {
        "extraction_failed",
        "selector_not_found",
        "price_not_found",
        "run_reaped",
        "blocked_address",
        "invalid_url",
        "redirect_blocked",
        "invalid_request",
        "http_client_error",
        "bot_challenge",
        "js_required_hint",
        "unsupported_content_type",
        "response_too_large",
        "scan_not_configured",
        "scan_rejected",
        "no_items",
        "sitemap_empty",
        "readme_not_found",
        "insecure_transport",
    }
)

_TERMINAL_SKIP_STATUSES = frozenset(
    {
        RunStatus.SUCCEEDED.value,
        RunStatus.CANCELLED.value,
        RunStatus.SKIPPED.value,
    }
)


def _is_transport_error(code: str | None) -> bool:
    err_code = (code or "").lower()
    is_4xx = err_code.startswith("http_4") and err_code != "http_429"
    return err_code not in _NON_TRANSPORT_ERRORS and not is_4xx


# Type alias for the fetch callback each actor supplies.
# Signature: (monitor, db) -> FetchResult
FetchFn = Callable[[Monitor, Session], FetchResult]

# Type alias for an optional pre-fetch hook that runs *before* the run is set
# to RUNNING.  It receives (monitor, run, db) and may return early (truthy)
# to abort execution (e.g. misrouted job, quota exceeded).
PreRunHook = Callable[[Monitor, MonitorRun, Session], bool]


def fail_run(
    db: Session,
    run: MonitorRun,
    code: str,
    message: str,
    *,
    http_status: int | None = None,
    latency_ms: int | None = None,
    from_statuses: tuple[str, ...] | None = None,
) -> None:
    """Mark a run as FAILED and persist immediately.

    The write is a fenced conditional UPDATE (``WHERE status = 'running'``),
    mirroring the claim fence and the reaper's transitions:

    * a run still RUNNING is transitioned to FAILED and the in-memory object
      is synced for callers that read ``run.*`` afterwards;
    * a run whose terminal state was already committed (e.g. the pipeline
      committed SUCCEEDED and ``record_run_outcome`` then raised) is **not**
      downgraded — a blind ``run.status = FAILED`` here would overwrite the
      committed result while its change event / outbox rows stay live.

    ``from_statuses`` widens the fence for callers that fail a run *before*
    claiming it (e.g. the browser-check quota hook sees a QUEUED run); it
    defaults to RUNNING only. ``latency_ms`` is carried through so fenced
    failure paths still record the fetch latency they observed.

    Any pending uncommitted state from the failing path is rolled back first,
    so the fence reads truth and nothing half-applied is flushed alongside.
    """
    # Read from __dict__ so we never trigger an autoflush on a pending-rollback session.
    monitor_id = vars(run).get("monitor_id")
    db.rollback()
    now = datetime.now(UTC)
    values: dict = {"error_code": code, "error_message": message, "finished_at": now}
    if http_status is not None:
        values["http_status"] = http_status
    if latency_ms is not None:
        values["latency_ms"] = latency_ms
    statuses = (RunStatus.RUNNING.value,) if from_statuses is None else tuple(from_statuses)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    fenced = db.execute(
        sa_update(MonitorRun)
        .where(
            MonitorRun.id == run.id,
            MonitorRun.status.in_(statuses),
        )
        .values(status=RunStatus.FAILED.value, **values)
    )
    db.commit()
    # rowcount exists on CursorResult; the Result stub omits it.
    if fenced.rowcount != 1:  # type: ignore[attr-defined]
        logger.info(
            "fail_run_fenced_off run_id=%s (terminal state already committed; not downgraded)",
            run.id,
        )
        return
    if monitor_id is None:
        monitor_id = getattr(run, "monitor_id", None)
    if monitor_id is not None:
        publish_monitor_event(monitor_id)
    run.status = RunStatus.FAILED.value
    run.error_code = code
    run.error_message = message
    if http_status is not None:
        run.http_status = http_status
    if latency_ms is not None:
        run.latency_ms = latency_ms
    run.finished_at = now


def dispatch_dramatiq(actor: object, item_ids: object, log_event: str) -> None:
    """Best-effort per-item Dramatiq enqueue; broker failures stay logged."""
    for item_id in item_ids:  # type: ignore[attr-defined]
        try:
            actor.send(str(item_id))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - DB state commits independently; reaper recovers
            logger.warning("%s item_id=%s", log_event, item_id, exc_info=True)


def enqueue_outbox(outbox_ids) -> None:
    """Best-effort dramatiq enqueue for outbox rows."""
    dispatch_dramatiq(
        deliver_outbox_message,
        outbox_ids,
        "outbox_enqueue_failed (row stays pending; reaper will retry)",
    )


def requeue_misrouted_run(db: Session, run: MonitorRun, target_actor: object, run_id: str) -> None:
    """Reset QUEUED timestamp and forward a misrouted run to the right queue."""
    now = datetime.now(UTC)
    if hasattr(db, "execute"):
        # Fence against a concurrent target-queue worker that already claimed
        # or completed the run while this worker sat past the pre-hook read.
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        res = db.execute(
            sa_update(MonitorRun)
            .where(
                MonitorRun.id == run.id,
                MonitorRun.status.in_((RunStatus.SCHEDULED.value, RunStatus.QUEUED.value)),
            )
            .values(
                status=RunStatus.QUEUED.value,
                queued_at=now,
            )
        )
        db.commit()
        if getattr(res, "rowcount", 0) != 1:
            logger.info("misrouted_run_requeue_fenced run_id=%s", run_id)
            return
        monitor_id = getattr(run, "monitor_id", None)
        if monitor_id is not None:
            publish_monitor_event(monitor_id)
        run.status = RunStatus.QUEUED.value
        run.queued_at = now
    else:
        if getattr(run, "status", None) not in (RunStatus.SCHEDULED.value, RunStatus.QUEUED.value):
            logger.info("misrouted_run_requeue_fenced run_id=%s", run_id)
            return
        run.status = RunStatus.QUEUED.value
        run.queued_at = now
        db.commit()
    target_actor.send(run_id)  # type: ignore[attr-defined]


def _charge_failed_check(db: Session, monitor: Monitor, run: MonitorRun | None = None) -> None:
    """Charge daily check quota for a run that failed before pipeline accounting.

    Committed independently after ``fail_run`` so the rollback inside
    ``fail_run`` never discards it, skipped when already reserved at claim time,
    and skipped on minimal fake-session test doubles without ``get_bind``.
    """
    if getattr(run, "quota_reserved", False):
        return
    workspace_id = getattr(monitor, "workspace_id", None)
    if workspace_id is None or getattr(db, "get_bind", None) is None:
        return
    try:
        from app.services.usage import increment_checks

        increment_checks(db, workspace_id)
        if run is not None and hasattr(run, "quota_reserved"):
            run.quota_reserved = True
        db.commit()
    except Exception as exc:  # noqa: BLE001 - accounting must not mask run outcome
        logger.warning(
            "failed_check_quota_charge_error workspace_id=%s error=%s",
            workspace_id,
            exc,
        )
        db.rollback()


def _safe_in_memory_run_state(run: MonitorRun) -> tuple[str | None, str | None]:
    """Read in-memory status/error_code without triggering a DB refresh on a dirty session."""
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(run, raiseerr=False)
    if state is not None:
        return state.dict.get("status"), state.dict.get("error_code")
    return getattr(run, "status", None), getattr(run, "error_code", None)


def _safe_run_id(run: MonitorRun):
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(run, raiseerr=False)
    if state is not None and state.identity:
        return state.identity[0]
    if state is not None and "id" in state.dict:
        return state.dict["id"]
    return getattr(run, "id", None)


def probe_live_run_state(
    db: Session, run: MonitorRun, *, strict: bool = False, status_only: bool = False
) -> tuple[str | None, str | None]:
    """Fresh-read (status, error_code) for *run* outside the caller's transaction."""
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return _safe_in_memory_run_state(run)
    run_pk = _safe_run_id(run)
    try:
        from sqlalchemy.orm import Session as _Session

        bind = get_bind()
        engine = getattr(bind, "engine", bind)
        with _Session(bind=engine) as probe:
            if status_only:
                return probe.scalar(select(MonitorRun.status).where(MonitorRun.id == run_pk)), None
            row = probe.execute(
                select(MonitorRun.status, MonitorRun.error_code).where(MonitorRun.id == run_pk)
            ).one_or_none()
    except Exception as exc:  # noqa: BLE001 - probe failure must not suppress accounting
        if strict:
            raise
        logger.warning("reaper_claim_probe_failed run_id=%s error=%s", run_pk, exc)
        return _safe_in_memory_run_state(run)
    if row is None:
        return None, None
    return row[0], row[1]


def _probe_run_state(db: Session, run: MonitorRun) -> tuple[str | None, str | None]:
    return probe_live_run_state(db, run)


def _reaper_claimed(db: Session, run: MonitorRun) -> bool:
    """Fresh-read whether the reaper already claimed this run as FAILED.

    The worker's own session can still hold stale state (a terminal commit by
    the reaper is invisible to an open transaction), so probe through a fresh
    Session bound to the *caller's* engine, mirroring
    ``pipeline._live_run_status``. Session-like test doubles without a
    ``get_bind`` fall back to the in-memory run attributes.
    """
    status, error_code = _probe_run_state(db, run)
    return status == RunStatus.FAILED.value and error_code == "timeout_reaped"


def _run_already_succeeded(db: Session, run: MonitorRun) -> bool:
    """Fresh-read whether this run already committed SUCCEEDED."""
    status, _ = _probe_run_state(db, run)
    return status == RunStatus.SUCCEEDED.value


def _record_failure_outcome(
    db: Session,
    monitor: Monitor,
    run: MonitorRun,
    *,
    code: str | None,
    message: str | None,
) -> list:
    """Account a failed run unless the reaper already FAILED/timeout_reaped it.

    Two workers can otherwise count the same failure: the reaper transitions
    RUNNING -> FAILED(timeout_reaped) while this worker is still in its error
    handler, and an unconditional ``record_run_outcome`` then increments
    consecutive_failures a second time (and may fire duplicate notifications).
    Also skips failure accounting if the pipeline already committed SUCCEEDED
    and a post-commit step (e.g. record_run_outcome/enqueue_outbox) raised (#99).
    """
    if code == "run_reaped":
        logger.info(
            "run_outcome_skipped_reaped run_id=%s code=%s (pipeline returned run_reaped)",
            run.id,
            code,
        )
        return []
    live_status, live_error_code = _probe_run_state(db, run)
    if live_status == RunStatus.FAILED.value and live_error_code == "timeout_reaped":
        logger.info(
            "run_outcome_skipped_reaped run_id=%s code=%s (reaper already FAILED/timeout_reaped)",
            run.id,
            code,
        )
        return []
    if live_status in _TERMINAL_SKIP_STATUSES:
        logger.info(
            "run_outcome_skipped_terminal run_id=%s code=%s status=%s",
            run.id,
            code,
            live_status,
        )
        return []
    outbox_ids = record_run_outcome(
        db,
        monitor=monitor,
        succeeded=False,
        error_code=code,
        error_message=message,
    )
    db.commit()
    return list(outbox_ids or [])


def _handle_run_exception(
    db: Session,
    monitor: Monitor,
    run: MonitorRun,
    *,
    pipeline_entered: bool,
    code: str,
    message: str,
    http_status: int | None = None,
    domain: str | None = None,
    record_failure: bool = False,
    check_succeeded_first: bool = False,
) -> None:
    should_record_domain = record_failure and bool(domain) and _is_transport_error(code)
    if should_record_domain and domain and not check_succeeded_first:
        record_domain_failure(domain)
    fail_run(db, run, code, message, http_status=http_status)
    if should_record_domain and domain and check_succeeded_first:
        if not _run_already_succeeded(db, run):
            record_domain_failure(domain)
    if not pipeline_entered:
        _charge_failed_check(db, monitor, run)
    outbox_extra = _record_failure_outcome(db, monitor, run, code=code, message=message)
    enqueue_outbox(outbox_extra)


def execute_monitored_run(
    run_id: str,
    fetch_fn: FetchFn,
    *,
    pre_run_hook: PreRunHook | None = None,
    worker_label: str = "check",
) -> bool:
    """Execute the full lifecycle of a single monitor run.

    Parameters
    ----------
    run_id:
        Primary-key of the :class:`MonitorRun` row.
    fetch_fn:
        Callback that performs the actual content retrieval.
        Signature: ``(monitor, db) -> FetchResult``.
    pre_run_hook:
        Optional callback invoked *after* the monitor is loaded but *before*
        the run is set to ``RUNNING``.  Return ``True`` to abort the run
        (the hook is responsible for any DB mutations / re-routing).
    worker_label:
        Short label used in log messages (e.g. ``"check"`` or
        ``"browser_check"``).
    """
    domain: str | None = None
    succeeded = False
    with SessionLocal() as db:
        run = db.get(MonitorRun, UUID(run_id))
        if run is None:
            logger.warning("run_not_found run_id=%s", run_id)
            return False
        monitor = db.get(Monitor, run.monitor_id)
        if monitor is None:
            run.status = RunStatus.FAILED.value
            run.error_code = "internal_error"
            run.error_message = "Monitor missing"
            run.finished_at = datetime.now(UTC)
            db.commit()
            return False

        # Fencing gate: a pre-run hook may bounce a run to another queue by
        # flipping its status, so it must only ever run while the run hasn't
        # started. Without this gate, a redelivered message arriving after
        # the bounce-target worker already finished the run could flip a
        # terminal SUCCEEDED/FAILED run back to QUEUED and re-execute the
        # whole pipeline (duplicate snapshot, change event, notifications
        # and usage increments). The conditional claim below is the actual
        # fence for execution; this gate is the fence for hooks.
        if run.status not in (RunStatus.SCHEDULED.value, RunStatus.QUEUED.value):
            logger.info("run_not_started_allowed run_id=%s status=%s", run_id, run.status)
            return False

        # --- optional pre-run hook (misrouted-job check, quota, etc.) ---
        if pre_run_hook is not None and pre_run_hook(monitor, run, db):
            return False

        # Idempotency guard: claim the run atomically.  Dramatiq at-least-once
        # redelivery can hand the same run_id to two workers, and a read-then-set
        # terminal check lets both through (duplicate snapshots, change events,
        # notifications, usage counts).  A conditional UPDATE is race-safe: only
        # one worker transitions QUEUED/SCHEDULED -> RUNNING; the loser sees
        # rowcount 0 and exits.  Terminal runs are simply not claimable, so a
        # redelivered finished run can never be re-processed.
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        claimed = db.execute(
            sa_update(MonitorRun)
            .where(
                MonitorRun.id == run.id,
                MonitorRun.status.in_((RunStatus.SCHEDULED.value, RunStatus.QUEUED.value)),
            )
            .values(
                status=RunStatus.RUNNING.value,
                started_at=datetime.now(UTC),
            )
        )
        db.commit()
        # rowcount exists on CursorResult; the Result stub omits it.
        if claimed.rowcount != 1:  # type: ignore[attr-defined]
            logger.info("run_not_claimable run_id=%s", run_id)
            return False
        publish_monitor_event(monitor.id)

        slot_acquired = False
        pipeline_entered = False
        try:
            domain = assert_domain_allowed(monitor.url)
            acquire_domain_slot(domain)
            slot_acquired = True

            result = fetch_fn(monitor, db)

            pipeline_entered = True
            pipeline = apply_fetch_result(
                db, monitor=monitor, run=run, result=result, store_raw=True
            )

            if pipeline.status == RunStatus.SUCCEEDED.value:
                record_domain_success(domain)
                outbox_extra = record_run_outcome(db, monitor=monitor, succeeded=True)
                db.commit()
                succeeded = True
            else:
                if _is_transport_error(pipeline.error_code):
                    record_domain_failure(domain)
                outbox_extra = _record_failure_outcome(
                    db,
                    monitor,
                    run,
                    code=pipeline.error_code,
                    message=pipeline.error_message,
                )

            outbox_ids = list(pipeline.outbox_ids or []) + [str(x) for x in outbox_extra]
            enqueue_outbox(outbox_ids)

            if pipeline.is_baseline:
                logger.info("baseline_set monitor_id=%s run_id=%s", monitor.id, run.id)
            elif pipeline.unchanged:
                logger.info("unchanged monitor_id=%s run_id=%s", monitor.id, run.id)
            elif pipeline.change_event_id:
                logger.info("change_detected monitor_id=%s run_id=%s", monitor.id, run.id)

        except DomainBlocked as exc:
            _handle_run_exception(
                db,
                monitor,
                run,
                pipeline_entered=pipeline_entered,
                code="blocked_address",
                message=str(exc),
            )
        except SSRFError as exc:
            _handle_run_exception(
                db,
                monitor,
                run,
                pipeline_entered=pipeline_entered,
                code=exc.code,
                message=str(exc),
            )
        except FetchError as exc:
            _handle_run_exception(
                db,
                monitor,
                run,
                pipeline_entered=pipeline_entered,
                code=exc.code,
                message=str(exc),
                http_status=exc.http_status,
                domain=domain,
                record_failure=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("%s_failed run_id=%s", worker_label, run_id)
            # Roll back first via fenced fail_run before probing run state or
            # recording domain failure: if apply_fetch_result failed on flush,
            # `db` is in PendingRollbackError state and `run` may be expired.
            _handle_run_exception(
                db,
                monitor,
                run,
                pipeline_entered=pipeline_entered,
                code="internal_error",
                message=str(exc)[:2000],
                domain=domain,
                record_failure=True,
                check_succeeded_first=True,
            )
        finally:
            # Only release a slot we actually acquired.  If assert_domain_allowed
            # or acquire_domain_slot raised (e.g. DomainBlocked), slot_acquired
            # stays False and we must NOT decrement the counter — otherwise the
            # per-domain concurrency counter leaks negative.
            if slot_acquired and domain:
                release_domain_slot(domain)
    return succeeded
