"""Async AI enrichment worker — non-blocking LLM summaries.

When `AI_ASYNC_ENRICHMENT=true` the pipeline creates a heuristic ChangeEvent
immediately and delegates LLM work here so the `http_checks` worker never
blocks on the LLM. The actor runs on its own `ai_enrichment` queue with its
own worker process, so an LLM stall cannot delay site checks. It updates the
ChangeEvent in-place and then queues notifications (respecting is_noise).
"""

from __future__ import annotations

import inspect
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

import dramatiq
from sqlalchemy import select
from sqlalchemy import update as sa_update

from app.config import get_settings
from app.db import SessionLocal
from app.models import ChangeEvent, Monitor, Snapshot, Workspace
from app.models.entities import LIST_DIFF_MODES
from app.services.ai_summary import (
    TRIAGE_MARKER,
    AIEnrichment,
    apply_triage_reason,
    workspace_llm_config,
)
from app.workers.broker import redis_broker  # noqa: F401

logger = logging.getLogger(__name__)

_TEMPLATE_PLACEHOLDER_RE = re.compile(
    r"^.+?: likely (?:pricing|availability|legal|content|design|api|security|other) change\."
)


def _is_heuristic_placeholder(change: ChangeEvent, monitor: Monitor) -> bool:
    summary = change.ai_summary or ""
    if not summary:
        return True
    if "[Pending" in summary or summary == (change.diff_summary or ""):
        return True
    if summary.startswith(f"{monitor.name}: likely "):
        return True
    # Survives a monitor rename between ChangeEvent creation and worker run.
    return (
        getattr(change, "title", None) is None
        and getattr(change, "impact", None) is None
        and getattr(change, "confidence", None) is None
        and bool(_TEMPLATE_PLACEHOLDER_RE.match(summary))
    )


AI_ENRICHMENT_RECOVERY_AGE = timedelta(minutes=30)
AI_ENRICHMENT_RECOVERY_BATCH_SIZE = 100
AI_ENRICHMENT_CLAIM_TTL = timedelta(minutes=5)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _defer_enrichment(
    change_event_id: str,
    diff_text: str | None,
    *,
    delay_ms: int,
) -> None:
    """Re-enqueue enrichment after an active lease expires without burning retries."""
    try:
        enrich_change_event.send_with_options(
            args=(change_event_id, diff_text),
            delay=delay_ms,
        )
    except Exception as exc:  # noqa: BLE001 - recovery sweep catches broker failures
        logger.debug(
            "ai_enrich_defer_failed change_id=%s delay_ms=%d error=%s",
            change_event_id,
            delay_ms,
            exc,
        )


def _reconstruct_diff_text(db, monitor: Monitor, change: ChangeEvent) -> str:
    """Rebuild diff text from stored snapshots when not passed through the queue."""
    from app.services.diffing import unified_diff
    from app.services.storage import get_bytes
    from app.services.structured import diff_lists, items_from_normalized

    try:
        prev_text = ""
        new_text = ""
        prev_snap_id = getattr(change, "previous_snapshot_id", None)
        if prev_snap_id:
            prev_snap = db.get(Snapshot, prev_snap_id)
            prev_key = (
                getattr(prev_snap, "text_object_key", None) if prev_snap is not None else None
            )
            if prev_snap is not None:
                if prev_key:
                    b = get_bytes(prev_key)
                    prev_text = b.decode("utf-8") if b else (prev_snap.normalized_text or "")
                else:
                    prev_text = prev_snap.normalized_text or ""
        new_snap_id = getattr(change, "new_snapshot_id", None)
        new_snap = db.get(Snapshot, new_snap_id) if new_snap_id else None
        new_key = getattr(new_snap, "text_object_key", None) if new_snap is not None else None
        if new_snap is not None:
            if new_key:
                b = get_bytes(new_key)
                new_text = b.decode("utf-8") if b else (new_snap.normalized_text or "")
            else:
                new_text = new_snap.normalized_text or ""
        if monitor.mode in LIST_DIFF_MODES:
            ld = diff_lists(
                items_from_normalized(prev_text),
                items_from_normalized(new_text),
                mode=monitor.mode,
            )
            return ld.as_text_diff()
        return unified_diff(prev_text, new_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "ai_enrich_diff_reconstruct_failed change_id=%s error=%s",
            getattr(change, "id", None),
            exc,
        )
        # NOTE: no boolean operators here — this except clause is
        # matched by a lint rule that forbids them inside handlers.
        fallback_summary = change.diff_summary
        return fallback_summary if fallback_summary else ""


def _recover_pending_enrichment(
    db,
    change_event_id: uuid.UUID,
    diff_text: str | None = None,
    *,
    require_pending: bool = False,
    claim_stale_before: datetime | None = None,
    pending_screenshot: list[tuple[uuid.UUID, uuid.UUID, str]] | None = None,
) -> tuple[list[uuid.UUID], list[uuid.UUID]] | None:
    change = db.scalar(
        select(ChangeEvent).where(ChangeEvent.id == change_event_id).with_for_update()
    )
    if change is None or (require_pending and not change.ai_enrichment_pending):
        return None
    if claim_stale_before is not None:
        active_claim = _as_utc(getattr(change, "ai_enrichment_claimed_at", None))
        if active_claim is not None and active_claim > claim_stale_before:
            return None
    monitor = db.get(Monitor, change.monitor_id)
    if monitor is None:
        return None
    if change.is_noise:
        if getattr(change, "ai_enrichment_pending", False):
            change.ai_enrichment_pending = False
            if hasattr(change, "ai_enrichment_claimed_at"):
                change.ai_enrichment_claimed_at = None
            return [], []
        return None

    from app.models import NotificationOutbox

    existing = db.scalar(
        select(NotificationOutbox.id)
        .where(NotificationOutbox.change_event_id == change.id)
        .limit(1)
    )
    if existing is not None:
        if getattr(change, "ai_enrichment_pending", False):
            change.ai_enrichment_pending = False
            if hasattr(change, "ai_enrichment_claimed_at"):
                change.ai_enrichment_claimed_at = None
            return [], []
        return None

    fallback_summary = change.ai_summary or change.diff_summary or "Content changed"
    if fallback_summary.startswith("[Pending"):
        fallback_summary = change.diff_summary or "Content changed"
    if not isinstance(diff_text, str):
        diff_text = _reconstruct_diff_text(db, monitor, change)
    change.ai_summary = fallback_summary
    change.ai_enrichment_pending = False
    if hasattr(change, "ai_enrichment_claimed_at"):
        change.ai_enrichment_claimed_at = None
    fallback = AIEnrichment(
        summary=fallback_summary,
        category=change.change_category or "other",
        provider="heuristic",
        title=change.title,
        impact=change.impact,
        confidence=change.confidence,
    )

    from app.services.pipeline import _ChangeContext, _queue_notifications

    ctx = _ChangeContext(
        summary=fallback_summary,
        diff_text=diff_text,
        enrichment=fallback,
    )
    if pending_screenshot is not None and bool(getattr(monitor, "screenshots_enabled", False)):
        pending_screenshot.append((change.id, monitor.id, monitor.mode))
    return _queue_notifications(db, monitor, change, ctx)


def _enqueue_deferred_screenshots(
    targets: list[tuple[uuid.UUID, uuid.UUID, str]],
) -> None:
    if not targets:
        return
    from app.services.pipeline import _enqueue_alert_screenshot

    for cid, mid, mode in targets:
        _enqueue_alert_screenshot(cid, mid, mode, is_noise=False)


def _dispatch_recovery_notifications(
    outbox_ids: list[uuid.UUID], webhook_ids: list[uuid.UUID]
) -> None:
    from app.workers.run_guard import dispatch_dramatiq

    if webhook_ids:
        from app.workers.webhooks import deliver_webhook_message

        dispatch_dramatiq(
            deliver_webhook_message, webhook_ids, "webhook_enqueue_failed async_fallback"
        )
    if outbox_ids:
        from app.workers.notifications import deliver_outbox_message

        dispatch_dramatiq(
            deliver_outbox_message, outbox_ids, "notification_enqueue_failed async_fallback"
        )


def recover_stale_ai_enrichments(db, now: datetime | None = None) -> int:
    """Create fallback notifications for old async changes the worker missed."""
    now = now or datetime.now(UTC)
    cutoff = now - AI_ENRICHMENT_RECOVERY_AGE
    claim_stale_before = now - AI_ENRICHMENT_CLAIM_TTL

    from app.models import NotificationOutbox

    stale_change_ids = db.scalars(
        select(ChangeEvent.id)
        .where(
            ChangeEvent.ai_enrichment_pending.is_(True),
            ChangeEvent.is_noise.is_(False),
            ChangeEvent.created_at < cutoff,
            (ChangeEvent.ai_enrichment_claimed_at.is_(None))
            | (ChangeEvent.ai_enrichment_claimed_at <= claim_stale_before),
            ~select(NotificationOutbox.id)
            .where(NotificationOutbox.change_event_id == ChangeEvent.id)
            .exists(),
        )
        .order_by(ChangeEvent.created_at.asc())
        .limit(AI_ENRICHMENT_RECOVERY_BATCH_SIZE)
    ).all()

    recover_params = inspect.signature(_recover_pending_enrichment).parameters
    supports_claim_check = "claim_stale_before" in recover_params
    supports_screenshot = "pending_screenshot" in recover_params
    recovered = 0
    for change_id in stale_change_ids:
        pending_screenshot: list[tuple[uuid.UUID, uuid.UUID, str]] = []
        try:
            with db.begin_nested():
                recover_kwargs: dict = {"require_pending": True}
                if supports_claim_check:
                    recover_kwargs["claim_stale_before"] = claim_stale_before
                if supports_screenshot:
                    recover_kwargs["pending_screenshot"] = pending_screenshot
                notifications = _recover_pending_enrichment(db, change_id, **recover_kwargs)
            if notifications is None:
                continue
            db.commit()
        except Exception:  # noqa: BLE001 - isolate failures to this event
            db.rollback()
            logger.exception("ai_enrich_sweep_failed change_id=%s", change_id)
            continue
        recovered += 1
        _enqueue_deferred_screenshots(pending_screenshot)
        _dispatch_recovery_notifications(*notifications)
    return recovered


@dramatiq.actor(queue_name="ai_enrichment", max_retries=3, time_limit=60_000)
def recover_exhausted_enrichment(message_data: dict, retry_info: dict) -> None:
    """Create notifications from the committed heuristic when AI retries end."""
    args = (message_data or {}).get("args") or []
    kwargs = (message_data or {}).get("kwargs") or {}
    change_event_id = args[0] if args else kwargs.get("change_event_id")
    if not change_event_id:
        logger.error("ai_enrich_exhausted_missing_change_id")
        return
    try:
        change_uuid = uuid.UUID(str(change_event_id))
    except (TypeError, ValueError, AttributeError):
        logger.error("ai_enrich_exhausted_invalid_change_id value=%s", change_event_id)
        return

    logger.warning(
        "ai_enrich_retries_exhausted change_id=%s retries=%s",
        change_uuid,
        (retry_info or {}).get("retries"),
    )
    diff_text = args[1] if len(args) > 1 else kwargs.get("diff_text")
    pending_screenshot: list[tuple[uuid.UUID, uuid.UUID, str]] = []
    supports_screenshot = (
        "pending_screenshot" in inspect.signature(_recover_pending_enrichment).parameters
    )
    with SessionLocal() as db:
        try:
            notifications = (
                _recover_pending_enrichment(
                    db,
                    change_uuid,
                    diff_text,
                    pending_screenshot=pending_screenshot,
                )
                if supports_screenshot
                else _recover_pending_enrichment(db, change_uuid, diff_text)
            )
            if notifications is None:
                return
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("ai_enrich_fallback_queue_failed change_id=%s", change_uuid)
            raise
    _enqueue_deferred_screenshots(pending_screenshot)
    _dispatch_recovery_notifications(*notifications)


@dramatiq.actor(
    queue_name="ai_enrichment",
    max_retries=3,
    time_limit=90_000,
    on_retry_exhausted=recover_exhausted_enrichment.actor_name,
)
def enrich_change_event(change_event_id: str, diff_text: str | None = None) -> None:
    """Enrich an existing ChangeEvent with LLM summary/category/noise."""
    from app.services.ai_summary import enrich_change
    from app.services.usage import increment_ai_tokens

    settings = get_settings()
    try:
        change_uuid = uuid.UUID(str(change_event_id))
    except (TypeError, ValueError, AttributeError):
        logger.error("ai_enrich_invalid_change_id value=%s", change_event_id)
        return

    with SessionLocal() as db:
        change = db.get(ChangeEvent, change_uuid)
        if change is None:
            logger.warning("ai_enrich_missing change_id=%s", change_event_id)
            return
        monitor = db.get(Monitor, change.monitor_id)
        if monitor is None:
            return
        workspace = db.get(Workspace, change.workspace_id)
        if workspace is None:
            return

        # Deterministic conditional suppression is authoritative. Never let a
        # delayed worker turn a suppressed event back into a notification.
        if change.is_noise and (change.ai_summary or "").startswith("[Conditional]"):
            logger.info("ai_enrich_skip_conditional change_id=%s", change_event_id)
            return

        # Idempotency check: skip if already enriched by LLM
        # The placeholder is produced by template_summary(), which starts with
        # "<monitor name>: likely ". A genuine LLM summary that merely contains
        # the word "likely" must not be re-enriched (and re-billed) on retry.
        if change.ai_summary and not _is_heuristic_placeholder(change, monitor):
            if getattr(change, "ai_enrichment_pending", False):
                change.ai_enrichment_pending = False
                if hasattr(change, "ai_enrichment_claimed_at"):
                    change.ai_enrichment_claimed_at = None
                db.commit()
            logger.info("ai_enrich_already_done change_id=%s", change_event_id)
            return

        # Atomically claim this pending enrichment before invoking the LLM so
        # concurrent Dramatiq redeliveries or inline fallbacks cannot double-bill.
        claim_ts = datetime.now(UTC)
        stale_before = claim_ts - AI_ENRICHMENT_CLAIM_TTL
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        claim_res = db.execute(
            sa_update(ChangeEvent)
            .where(
                ChangeEvent.id == change.id,
                ChangeEvent.ai_enrichment_pending.is_(True),
                ChangeEvent.is_noise.is_(False),
                (ChangeEvent.ai_enrichment_claimed_at.is_(None))
                | (ChangeEvent.ai_enrichment_claimed_at <= stale_before),
            )
            .values(ai_enrichment_claimed_at=claim_ts)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if getattr(claim_res, "rowcount", 0) != 1:
            state_row = (
                db.execute(
                    select(
                        ChangeEvent.ai_enrichment_pending,
                        ChangeEvent.is_noise,
                        ChangeEvent.ai_enrichment_claimed_at,
                    ).where(ChangeEvent.id == change.id)
                ).first()
                if hasattr(db, "get_bind")
                else (
                    getattr(change, "ai_enrichment_pending", False),
                    getattr(change, "is_noise", False),
                    getattr(change, "ai_enrichment_claimed_at", None),
                )
            )
            if state_row is not None:
                still_pending, is_noise_now, active_claim = state_row
                claimed_utc = _as_utc(active_claim)
                if still_pending and not is_noise_now and claimed_utc is not None:
                    remaining_ms = int(
                        (
                            (claimed_utc + AI_ENRICHMENT_CLAIM_TTL) - datetime.now(UTC)
                        ).total_seconds()
                        * 1000
                    )
                    max_delay_ms = int(AI_ENRICHMENT_CLAIM_TTL.total_seconds() * 1000) + 5_000
                    delay_ms = max(1_000, min(remaining_ms + 1_000, max_delay_ms))
                    _defer_enrichment(change_event_id, diff_text, delay_ms=delay_ms)
            logger.info("ai_enrich_claim_skipped change_id=%s", change_event_id)
            return

        change_id_val = change.id
        workspace_id_val = workspace.id

        def _release_claim_on_error() -> None:
            try:
                # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
                db.execute(
                    sa_update(ChangeEvent)
                    .where(
                        ChangeEvent.id == change_id_val,
                        ChangeEvent.ai_enrichment_pending.is_(True),
                        ChangeEvent.ai_enrichment_claimed_at == claim_ts,
                    )
                    .values(ai_enrichment_claimed_at=None)
                    .execution_options(synchronize_session=False)
                )
                db.commit()
            except Exception as release_exc:  # noqa: BLE001
                logger.debug("ai_enrich_claim_release_failed error=%s", release_exc)
                db.rollback()

        try:
            # Reconstruct diff_text if not supplied (fallback)
            if diff_text is None:
                diff_text = _reconstruct_diff_text(db, monitor, change)

            from app.services.usage import QuotaExceeded, assert_can_use_ai

            try:
                assert_can_use_ai(db, workspace)
                quota_ok = True
            except QuotaExceeded as exc:
                quota_ok = False
                logger.warning(
                    "ai_enrich_quota_exceeded workspace_id=%s error=%s", workspace.id, exc
                )

            provider_config_valid = True
            try:
                llm_cfg = workspace_llm_config(workspace)
            except ValueError as exc:
                logger.warning(
                    "workspace_llm_config_invalid workspace_id=%s error=%s",
                    workspace.id,
                    exc,
                )
                llm_cfg = None
                provider_config_valid = False

            enrichment = enrich_change(
                workspace_id=workspace.id,
                monitor_name=monitor.name,
                url=monitor.url,
                mode=monitor.mode,
                deterministic_summary=change.diff_summary or "Content changed",
                diff_text=diff_text or "",
                enabled=bool(
                    workspace.ai_summaries_enabled
                    and settings.ai_summaries_enabled
                    and provider_config_valid
                    and quota_ok
                ),
                watch_note=getattr(monitor, "watch_note", None),
                llm=llm_cfg,
                brand=getattr(monitor, "brand", None),
                semantic_trigger=getattr(monitor, "semantic_trigger", None),
                raise_on_llm_error=True,
            )

            if hasattr(db, "get_bind"):
                locked = db.scalar(
                    select(ChangeEvent).where(ChangeEvent.id == change.id).with_for_update()
                )
                if (
                    locked is None
                    or not getattr(locked, "ai_enrichment_pending", False)
                    or getattr(locked, "is_noise", False)
                    or _as_utc(getattr(locked, "ai_enrichment_claimed_at", None))
                    != _as_utc(claim_ts)
                ):
                    db.rollback()
                    logger.warning("ai_enrich_commit_fence_lost change_id=%s", change_event_id)
                    return
                change = locked

            # Update ChangeEvent
            change.ai_summary = enrichment.summary
            change.ai_enrichment_pending = False
            if hasattr(change, "ai_enrichment_claimed_at"):
                change.ai_enrichment_claimed_at = None
            change.change_category = enrichment.category
            change.title = getattr(enrichment, "title", None)
            change.impact = getattr(enrichment, "impact", None)
            change.confidence = getattr(enrichment, "confidence", None)
            change.is_noise = bool(enrichment.is_noise)
            noise_surfaced = (
                enrichment.is_noise
                and bool(enrichment.noise_reason)
                and not enrichment.summary.startswith(TRIAGE_MARKER)
            )
            if noise_surfaced and enrichment.noise_reason:
                # The reason goes on the first line, the model's own summary of
                # what changed follows below it — the reason alone used to replace
                # the summary, hiding the actual change.
                change.ai_summary = apply_triage_reason(
                    enrichment,
                    enrichment.noise_reason,
                    watch_note=getattr(monitor, "watch_note", None),
                ).summary

            # Token accounting
            try:
                if enrichment.tokens_used:
                    increment_ai_tokens(db, monitor.workspace_id, n=enrichment.tokens_used)
            except Exception:  # noqa: BLE001
                logger.warning("ai_token_accounting_failed workspace_id=%s", monitor.workspace_id)

            # Keep enrichment and notification rows in one transaction. If outbox
            # creation fails, Dramatiq retries from the original placeholder instead
            # of leaving an enriched event that can never notify.
            if enrichment.is_noise:
                db.commit()
                logger.info(
                    "ai_enrich_done change_id=%s category=%s is_noise=%s tokens=%s",
                    change_event_id,
                    enrichment.category,
                    enrichment.is_noise,
                    enrichment.tokens_used,
                )
                return

            # Check if outbox already has entries for this change
            from app.models import NotificationOutbox

            has_outbox = db.scalar(
                select(NotificationOutbox.id)
                .where(NotificationOutbox.change_event_id == change.id)
                .limit(1)
            )
            if has_outbox is not None:
                # The LLM enrichment fields were staged above. With no commit they
                # are rolled back when the session closes, leaving the
                # heuristic_pending placeholder and forcing a repeat LLM call on
                # the next retry. Notifications already exist, so commit here.
                db.commit()
                return

            # Reuse pipeline's queuing logic
            from app.services.pipeline import _ChangeContext, _queue_notifications

            ctx = _ChangeContext(
                summary=change.diff_summary or "",
                diff_text=diff_text or "",
                enrichment=enrichment,
            )
            outbox_ids, webhook_ids = _queue_notifications(db, monitor, change, ctx)
            monitor_id_val = monitor.id
            monitor_mode_val = monitor.mode
            screenshots_enabled_val = bool(getattr(monitor, "screenshots_enabled", False))
            db.commit()
        except BaseException as exc:  # noqa: BLE001 - also catch TimeLimitExceeded (BaseException)
            db.rollback()
            from app.services.ai_summary import TransientLLMError

            if isinstance(exc, TransientLLMError) and exc.tokens_used:
                try:
                    increment_ai_tokens(db, workspace_id_val, n=exc.tokens_used)
                    db.commit()
                except Exception:  # noqa: BLE001
                    db.rollback()
                    logger.warning("ai_token_accounting_failed workspace_id=%s", workspace_id_val)
            _release_claim_on_error()
            if isinstance(exc, Exception):
                logger.exception("ai_enrich_failed change_id=%s", change_event_id)
            else:
                logger.warning("ai_enrich_interrupted change_id=%s exc=%r", change_event_id, exc)
            raise

        logger.info(
            "ai_enrich_done change_id=%s category=%s is_noise=%s tokens=%s",
            change_event_id,
            enrichment.category,
            enrichment.is_noise,
            enrichment.tokens_used,
        )
        if screenshots_enabled_val:
            _enqueue_deferred_screenshots([(change_id_val, monitor_id_val, monitor_mode_val)])
        if webhook_ids or outbox_ids:
            _dispatch_recovery_notifications(outbox_ids, webhook_ids)
