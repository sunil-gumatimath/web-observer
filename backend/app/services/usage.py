"""Workspace usage counters and daily quota checks.

Counter rows are created with an upsert (``INSERT ... ON CONFLICT DO
NOTHING``) so two workers racing on the first check of a day cannot blow up
with a unique-constraint IntegrityError, and every increment is an atomic SQL
``UPDATE x = x + n`` so concurrent transactions cannot lose increments via
read-modify-write last-writer-wins.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import case, event, select
from sqlalchemy import update as sa_update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import UsageCounter

logger = logging.getLogger(__name__)


def period_start_utc(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


_COUNTER_CACHE_PREFIX = "usage_counter"
_rollback_hook_installed = False


def _ensure_rollback_hook() -> None:
    global _rollback_hook_installed
    if _rollback_hook_installed:
        return
    _rollback_hook_installed = True

    @event.listens_for(Session, "after_rollback")
    def _clear_counter_cache_on_rollback(session: Session) -> None:
        info = getattr(session, "info", None)
        if not isinstance(info, dict):
            return
        stale = [k for k in info if isinstance(k, tuple) and k and k[0] == _COUNTER_CACHE_PREFIX]
        for k in stale:
            info.pop(k, None)


def get_or_create_counter(
    db: Session, workspace_id: uuid.UUID, *, now: datetime | None = None
) -> UsageCounter:
    _ensure_rollback_hook()
    start = period_start_utc(now)
    cache = getattr(db, "info", None)
    cache_key = (_COUNTER_CACHE_PREFIX, workspace_id, start)
    in_nested = bool(
        callable(getattr(db, "in_nested_transaction", None)) and db.in_nested_transaction()
    )
    if isinstance(cache, dict):
        cached_counter = cache.get(cache_key)
        if cached_counter is not None:
            return cached_counter

    if db.get_bind().dialect.name == "postgresql":
        # Fast path: most calls (e.g. GET /usage) hit an existing row. Doing a
        # single SELECT first avoids an unnecessary INSERT write round-trip +
        # second SELECT on every dashboard load.
        existing = db.scalar(
            select(UsageCounter).where(
                UsageCounter.workspace_id == workspace_id,
                UsageCounter.period_start == start,
            )
        )
        if existing is not None:
            if isinstance(cache, dict):
                cache[cache_key] = existing
            return existing
        # Upsert on the (workspace_id, period_start) unique constraint: two
        # workers racing on the first check of a day cannot blow up with a
        # unique-constraint IntegrityError mid-pipeline. DO NOTHING without an
        # explicit conflict target covers any unique conflict on the row.
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        stmt = pg_insert(UsageCounter).values(
            workspace_id=workspace_id,
            period_start=start,
            checks_count=0,
            notifications_count=0,
            storage_bytes=0,
        )
        db.execute(stmt.on_conflict_do_nothing())
    else:
        # Non-PostgreSQL dialects (e.g. SQLite unit tests): plain read-then-
        # insert, which is safe under a single writer per process.
        counter = db.scalar(
            select(UsageCounter).where(
                UsageCounter.workspace_id == workspace_id,
                UsageCounter.period_start == start,
            )
        )
        if counter is None:
            counter = UsageCounter(workspace_id=workspace_id, period_start=start)
            db.add(counter)
            db.flush()
            if isinstance(cache, dict) and not in_nested:
                cache[cache_key] = counter
        elif isinstance(cache, dict):
            cache[cache_key] = counter
        return counter
    db.flush()
    counter = db.execute(
        select(UsageCounter).where(
            UsageCounter.workspace_id == workspace_id,
            UsageCounter.period_start == start,
        )
    ).scalar_one()
    if isinstance(cache, dict) and not in_nested:
        cache[cache_key] = counter
    return counter


def _increment(db: Session, counter: UsageCounter, column: str, n: int) -> UsageCounter:
    # Atomic SQL increment: concurrent transactions can no longer lose
    # updates the way the old read-modify-write (`counter.x += n`) did.
    # Capture lookup fields before executing so a stale cached row dropped by
    # a savepoint rollback can be evicted and retried without touching expired state.
    counter_vars = vars(counter)
    ws_id = counter_vars.get("workspace_id")
    pstart = counter_vars.get("period_start")
    # pi-lens-ignore: python-sql-injection - fixed column name, params bound
    res = db.execute(
        sa_update(UsageCounter)
        .where(UsageCounter.id == counter.id)
        .values({column: getattr(UsageCounter, column) + n})
    )
    if res is not None and getattr(res, "rowcount", 1) == 0:
        cache = getattr(db, "info", None)
        if isinstance(cache, dict) and ws_id is not None and pstart is not None:
            cache.pop((_COUNTER_CACHE_PREFIX, ws_id, pstart), None)
        if ws_id is not None:
            fresh = get_or_create_counter(db, ws_id, now=pstart)
            # pi-lens-ignore: python-sql-injection - fixed column name, params bound
            retry_res = db.execute(
                sa_update(UsageCounter)
                .where(UsageCounter.id == fresh.id)
                .values({column: getattr(UsageCounter, column) + n})
            )
            if retry_res is not None and getattr(retry_res, "rowcount", 1) == 0:
                logger.warning(
                    "usage_counter_increment_missed workspace_id=%s column=%s counter_id=%s",
                    ws_id,
                    column,
                    fresh.id,
                )
            counter = fresh
    # Expire so the next read reloads the summed value from the DB.
    db.expire(counter)
    return counter


def increment_checks(db: Session, workspace_id: uuid.UUID, *, n: int = 1) -> UsageCounter:
    counter = get_or_create_counter(db, workspace_id)
    return _increment(db, counter, "checks_count", n)


def increment_notifications(db: Session, workspace_id: uuid.UUID, *, n: int = 1) -> UsageCounter:
    counter = get_or_create_counter(db, workspace_id)
    return _increment(db, counter, "notifications_count", n)


def add_storage_bytes(db: Session, workspace_id: uuid.UUID, *, nbytes: int) -> UsageCounter:
    counter = get_or_create_counter(db, workspace_id)
    return _increment(db, counter, "storage_bytes", max(0, nbytes))


def increment_ai_tokens(db: Session, workspace_id: uuid.UUID, *, n: int = 1) -> UsageCounter:
    if n <= 0:
        return get_or_create_counter(db, workspace_id)
    counter = get_or_create_counter(db, workspace_id)
    return _increment(db, counter, "ai_tokens", n)


def _free_plan():
    """Plan used when there is no workspace row (seed tools, defensive paths)."""
    from app.services.plans import PLANS

    return PLANS["free"]


def ai_token_limit(workspace) -> int:
    """Daily AI token ceiling for a workspace (0 means unlimited)."""
    if workspace is None:
        return int(_free_plan().ai_tokens_per_day)
    from app.services.plans import get_plan

    return int(get_plan(workspace).ai_tokens_per_day)


def assert_can_use_ai(db: Session, workspace) -> None:
    """Raise QuotaExceeded before an LLM call when today's budget is spent."""
    limit = ai_token_limit(workspace)
    if limit <= 0:
        return
    counter = get_or_create_counter(db, workspace.id)
    if (getattr(counter, "ai_tokens", 0) or 0) >= limit:
        raise QuotaExceeded(f"Daily AI token quota exceeded ({limit} tokens/day)")


def try_reserve_ai_tokens_for_counter(
    db: Session, workspace, *, estimated: int = 1
) -> tuple[int, uuid.UUID | None]:
    """Atomically reserve an estimated AI token budget and return ``(reserved, counter_id)``.

    Returning the owning counter ID lets :func:`reconcile_ai_tokens` refund or
    reconcile the exact day row even if a request crosses UTC midnight.
    """
    limit = ai_token_limit(workspace)
    if limit <= 0:
        return 0, None
    reserve = max(1, int(estimated))
    counter = get_or_create_counter(db, workspace.id)
    counter_id = counter.id
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    res = db.execute(
        sa_update(UsageCounter)
        .where(
            UsageCounter.id == counter_id,
            UsageCounter.ai_tokens < limit,
        )
        .values(ai_tokens=UsageCounter.ai_tokens + reserve)
    )
    db.expire(counter)
    # rowcount exists on CursorResult; the Result stub omits it.
    if getattr(res, "rowcount", 0) != 1:
        raise QuotaExceeded(f"Daily AI token quota exceeded ({limit} tokens/day)")
    return reserve, counter_id


def try_reserve_ai_tokens(db: Session, workspace, *, estimated: int = 1) -> int:
    """Atomically reserve an estimated AI token budget under the daily limit.

    Returns the number of tokens reserved (``0`` when the plan is unlimited),
    or raises :class:`QuotaExceeded` if today's budget is already exhausted.
    Pair with :func:`reconcile_ai_tokens` once the provider reports actual usage.
    """
    reserved, _counter_id = try_reserve_ai_tokens_for_counter(db, workspace, estimated=estimated)
    return reserved


def reconcile_ai_tokens(
    db: Session,
    workspace_id: uuid.UUID,
    *,
    reserved: int,
    actual: int,
    counter_id: uuid.UUID | None = None,
) -> None:
    """Adjust the owning AI token counter from *reserved* to *actual* (never below 0)."""
    delta = max(0, int(actual)) - max(0, int(reserved))
    if delta == 0:
        return
    if counter_id is not None:
        counter = db.get(UsageCounter, counter_id)
        if counter is None:
            return
    else:
        counter = get_or_create_counter(db, workspace_id)
    if delta > 0:
        _increment(db, counter, "ai_tokens", delta)
        return
    refund = -delta
    # Single atomic conditional UPDATE avoids double-applying a clamp after subtracting.
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    db.execute(
        sa_update(UsageCounter)
        .where(UsageCounter.id == counter.id)
        .values(
            ai_tokens=case(
                (UsageCounter.ai_tokens >= refund, UsageCounter.ai_tokens - refund),
                else_=0,
            )
        )
    )
    db.expire(counter)


def notification_limit(workspace) -> int:
    """Daily notification ceiling for a workspace (0 means unlimited)."""
    if workspace is None or isinstance(workspace, uuid.UUID):
        return int(_free_plan().max_notifications_per_day)
    from app.services.plans import get_plan

    return int(get_plan(workspace).max_notifications_per_day)


def assert_can_use_notifications(db: Session, workspace) -> None:
    """Fail closed before an outbox row is created when today's quota is spent."""
    limit = notification_limit(workspace)
    if limit <= 0:
        return
    workspace_id = getattr(workspace, "id", workspace)
    counter = get_or_create_counter(db, workspace_id)
    if (counter.notifications_count or 0) >= limit:
        raise QuotaExceeded(f"Daily notification quota exceeded ({limit}/day)")


def try_reserve_notification_slot(db: Session, workspace) -> bool:
    """Atomically claim one daily notification slot if under the workspace's limit.

    Returns True when a slot was reserved (or the plan has no daily cap),
    False when the daily quota is already spent.
    """
    limit = notification_limit(workspace)
    if limit <= 0:
        return True
    workspace_id = getattr(workspace, "id", workspace)
    counter = get_or_create_counter(db, workspace_id)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    res = db.execute(
        sa_update(UsageCounter)
        .where(
            UsageCounter.id == counter.id,
            UsageCounter.notifications_count < limit,
        )
        .values(notifications_count=UsageCounter.notifications_count + 1)
    )
    db.expire(counter)
    # rowcount exists on CursorResult; the Result stub omits it.
    return res.rowcount == 1  # type: ignore[attr-defined]


class QuotaExceeded(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)


def check_limit(workspace) -> int:
    """Daily check ceiling for a workspace (0 means unlimited)."""
    if workspace is None or isinstance(workspace, uuid.UUID):
        return int(_free_plan().max_checks_per_day)
    from app.services.plans import get_plan

    return int(get_plan(workspace).max_checks_per_day)


def try_reserve_check_slot(db: Session, workspace_id: uuid.UUID) -> bool:
    """Atomically claim one daily check slot if under the workspace's limit.

    Returns True when a slot was reserved (or the plan has no daily cap),
    False when the daily quota is already spent.
    """
    from app.models import Workspace

    workspace = db.get(Workspace, workspace_id)
    limit = check_limit(workspace if workspace is not None else workspace_id)
    if limit <= 0:
        return True
    counter = get_or_create_counter(db, workspace_id)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    res = db.execute(
        sa_update(UsageCounter)
        .where(
            UsageCounter.id == counter.id,
            UsageCounter.checks_count < limit,
        )
        .values(checks_count=UsageCounter.checks_count + 1)
    )
    db.expire(counter)
    # rowcount exists on CursorResult; the Result stub omits it.
    return res.rowcount == 1  # type: ignore[attr-defined]


def release_check_slot(
    db: Session,
    workspace_id: uuid.UUID,
    *,
    reserved_at: datetime | None = None,
) -> None:
    """Refund one previously reserved daily check slot (never below zero)."""
    start = period_start_utc(reserved_at)
    db.execute(
        sa_update(UsageCounter)
        .where(
            UsageCounter.workspace_id == workspace_id,
            UsageCounter.period_start == start,
            UsageCounter.checks_count > 0,
        )
        .values(checks_count=UsageCounter.checks_count - 1)
    )


def assert_can_run_check(db: Session, workspace_id: uuid.UUID) -> None:
    from app.models import Workspace
    from app.services.plans import assert_can_run_check_for_workspace

    workspace = db.get(Workspace, workspace_id)
    if workspace is not None:
        assert_can_run_check_for_workspace(db, workspace)
        return
    limit = _free_plan().max_checks_per_day
    counter = get_or_create_counter(db, workspace_id)
    if counter.checks_count >= limit:
        raise QuotaExceeded(f"Daily check quota exceeded ({limit} checks/day)")


def usage_snapshot(db: Session, workspace_id: uuid.UUID, *, workspace=None) -> dict:
    from app.models import Workspace
    from app.services.plans import get_plan

    start = period_start_utc()
    # Read-only lookup: avoid INSERT ON CONFLICT + second SELECT on GET /usage
    # when no billable activity has happened yet today.
    counter = db.scalar(
        select(UsageCounter).where(
            UsageCounter.workspace_id == workspace_id,
            UsageCounter.period_start == start,
        )
    )
    if workspace is None:
        workspace = db.get(Workspace, workspace_id)
    plan = get_plan(workspace) if workspace is not None else None
    return {
        "workspace_id": str(workspace_id),
        "period_start": (counter.period_start if counter is not None else start).isoformat(),
        "checks_count": counter.checks_count if counter is not None else 0,
        "checks_limit": plan.max_checks_per_day if plan else _free_plan().max_checks_per_day,
        "notifications_count": counter.notifications_count if counter is not None else 0,
        "notifications_limit": notification_limit(workspace),
        "storage_bytes": counter.storage_bytes if counter is not None else 0,
        "ai_tokens": (getattr(counter, "ai_tokens", 0) or 0) if counter is not None else 0,
        "ai_tokens_limit": ai_token_limit(workspace),
        "max_monitors": plan.max_monitors if plan else _free_plan().max_monitors,
        "min_check_interval_minutes": plan.min_interval_minutes
        if plan
        else get_settings().min_check_interval_minutes,
        "plan": workspace.plan if workspace else "free",
        "plan_status": workspace.plan_status if workspace else "active",
    }
