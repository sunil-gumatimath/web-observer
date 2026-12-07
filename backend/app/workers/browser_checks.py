"""Browser (Playwright) check worker — separate queue and capacity."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import dramatiq

from app.config import get_settings
from app.db import SessionLocal
from app.models import ChangeEvent, Monitor, NotificationOutbox, Workspace
from app.models.entities import OutboxStatus, RunStatus, needs_browser
from app.services.browser_fetch import fetch_url_browser
from app.services.domain_guard import _redis
from app.services.fetcher import FetchResult
from app.workers.broker import redis_broker  # noqa: F401
from app.workers.run_guard import execute_monitored_run

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
settings = get_settings()


@dramatiq.actor(queue_name="browser_checks", max_retries=2, time_limit=180_000)
def run_browser_check(run_id: str) -> None:
    """Execute a JS-required or visual monitor run with Playwright."""

    rerouted_mode: list[str | None] = [None]
    bounced: list[bool] = [False]

    def _pre_run_hook(monitor, run, db):
        rerouted_mode[0] = monitor.mode
        # Defense-in-depth: the queue is derived from the mode (needs_browser),
        # so a monitor that does not need Playwright — a plain-HTTP mode, or one
        # whose js_required was switched off after this message was queued —
        # must not launch Chromium or charge the browser quota here.
        if not needs_browser(monitor):
            from app.workers.checks import run_http_check

            run.status = RunStatus.QUEUED.value
            # Restart the reaper's QUEUED clock: the browser backlog this
            # message waited in is gone, and the HTTP queue has its own, far
            # tighter cutoff — the old queued_at would read as a stuck run.
            run.queued_at = datetime.now(UTC)
            bounced[0] = True
            db.commit()
            run_http_check.send(run_id)
            return True

        # Daily browser-check quota per workspace, charged ONCE per run — not
        # once per message execution. Dramatiq is at-least-once, so a plain
        # INCR would burn quota for every retry of the same run; a per-run
        # receipt key makes the reservation idempotent.
        from app.services.plans import get_plan

        workspace = db.get(Workspace, monitor.workspace_id)
        if workspace is not None:
            limit = get_plan(workspace).max_browser_checks_per_day
        else:
            limit = settings.max_browser_checks_per_day
        day = datetime.now(UTC).strftime("%Y%m%d")
        bkey = f"browser_quota:{monitor.workspace_id}:{day}"
        rkey = f"browser_quota_run:{run.id}"
        r = _redis()
        # KEYS[1] = quota counter, KEYS[2] = per-run reservation receipt,
        # ARGV[1] = TTL seconds, ARGV[2] = daily limit. Returns the quota
        # counter after a *new* reservation (or overshoot before rollback), or
        # 0 when this run already reserved a slot.
        lua = """
        local already = redis.call('EXISTS', KEYS[2])
        if already == 1 then return 0 end
        local cur = redis.call('INCR', KEYS[1])
        if cur == 1 or redis.call('TTL', KEYS[1]) < 0 then
            redis.call('EXPIRE', KEYS[1], ARGV[1])
        end
        if cur > tonumber(ARGV[2]) then
            redis.call('DECR', KEYS[1])
            return cur
        end
        redis.call('SET', KEYS[2], '1', 'EX', ARGV[1])
        return cur
        """
        used_lua = True
        try:
            cur = int(str(r.eval(lua, 2, bkey, rkey, "86400", str(limit))))
        except Exception:
            # NOTE: keep boolean operators out of this handler — the
            # no-boolean-in-except lint scans the entire except subtree.
            used_lua = False
            already = r.exists(rkey)
            if already:
                return False
            fallback = r.incr(bkey)
            cur = int(str(fallback)) if fallback else 1
            if cur == 1:
                r.expire(bkey, 86_400)
            if cur <= limit:
                r.set(rkey, "1", ex=86_400)
        if cur and cur > limit:
            # The Lua path rolls back atomically before setting the receipt;
            # only the non-Lua fallback needs Python-side rollback.
            if not used_lua:
                try:
                    r.decr(bkey)
                except Exception as decr_exc:  # noqa: BLE001
                    logger.debug("browser_quota_rollback_failed error=%s", decr_exc)
            error_message = (
                f"Browser check daily quota exceeded (plan limit: {limit} browser checks/day)"
            )
            # This hook runs before the RUNNING claim, so widen the fence to
            # the pre-claim states; a reaper that already FAILED this QUEUED
            # run still wins and is not downgraded.
            from app.workers.run_guard import fail_run

            fail_run(
                db,
                run,
                "quota_exceeded",
                error_message,
                from_statuses=(
                    RunStatus.SCHEDULED.value,
                    RunStatus.QUEUED.value,
                    RunStatus.RUNNING.value,
                ),
            )
            return True
        return False

    def _fetch(monitor: Monitor, db: Session) -> FetchResult:
        if monitor.mode == "visual":
            from app.services.fetcher import FetchError, FetchResult
            from app.services.visual import (
                REGION_MISSING_MARKER,
                capture_with_provider_fallback,
                visual_to_fetch_result,
            )

            try:
                capture = capture_with_provider_fallback(
                    monitor.url,
                    timeout_seconds=max(monitor.timeout_seconds, 45),
                    clip_selector=monitor.css_selector,
                    wait_selector=getattr(monitor, "wait_selector", None),
                    ignore_selectors=getattr(monitor, "ignore_selectors", None),
                    allow_public_assets=True,
                )
            except FetchError as exc:
                # The clip region the monitor watches no longer exists. Once a
                # baseline exists that is a change ("region missing"), not a
                # permanently failing run. Without a baseline the run fails so
                # the user sees the selector is wrong.
                if exc.code != "clip_selector_not_found":
                    raise
                from app.services.pipeline import has_previous_success

                if not has_previous_success(db, monitor):
                    raise
                result = FetchResult(
                    final_url=monitor.url,
                    status_code=200,
                    content=b"",
                    text=REGION_MISSING_MARKER,
                    content_type="text/plain; charset=utf-8",
                    latency_ms=0,
                )
            else:
                if getattr(capture, "status_code", 200) < 400:
                    try:
                        from app.services.storage import put_bytes

                        put_bytes(
                            key=f"screenshots/{monitor.id}/{run_id}.png",
                            data=capture.png_bytes,
                            content_type="image/png",
                        )
                    except Exception as s_exc:
                        logger.debug("visual_screenshot_path_save_failed error=%s", s_exc)

                result = visual_to_fetch_result(capture, url=monitor.url)
        else:
            from app.workers.checks import (
                fetch_page_with_provider_fallback,
                fetch_product_price_with_provider,
            )

            wait_sel = getattr(monitor, "wait_selector", None)
            primary_kwargs = {"wait_selector": wait_sel} if wait_sel else None
            is_scoped_page = bool((monitor.css_selector or "").strip()) or bool(
                monitor.ignore_selectors
            )

            def _browser_fetch() -> FetchResult:
                return fetch_page_with_provider_fallback(
                    monitor.url,
                    monitor_mode=monitor.mode,
                    timeout_seconds=max(monitor.timeout_seconds, 45),
                    max_response_bytes=monitor.max_response_bytes,
                    respect_robots=False,
                    primary=fetch_url_browser,
                    primary_kwargs=primary_kwargs,
                    allow_provider_fallback=not is_scoped_page,
                )

            if monitor.mode == "product_price":
                result = fetch_product_price_with_provider(monitor, fallback_fetch=_browser_fetch)
            else:
                result = _browser_fetch()
        # Quota was reserved once for this run in _pre_run_hook (receipt key);
        # just refresh expiry — advisory housekeeping only.
        try:
            day = datetime.now(UTC).strftime("%Y%m%d")
            bkey = f"browser_quota:{monitor.workspace_id}:{day}"
            _redis().expire(bkey, 86_400)
        except Exception as exp_exc:  # noqa: BLE001 - TTL refresh is advisory
            logger.debug("browser_quota_ttl_refresh_failed error=%s", exp_exc)
        return result

    execute_monitored_run(
        run_id,
        _fetch,
        pre_run_hook=_pre_run_hook,
        worker_label="browser_check",
    )

    # Best-effort preview screenshot for the finished run (see
    # capture_run_screenshot). No-ops for visual mode (the check stored
    # its own capture — or recorded a missing clip region), failed runs, and
    # monitors with screenshots off. A job bounced to the HTTP worker above
    # must not launch Chromium here just to screenshot content this worker
    # never fetched.
    if bounced[0] or rerouted_mode[0] is None or rerouted_mode[0] == "visual":
        logger.debug(
            "run_screenshot_skipped rerouted_mode=%s bounced=%s",
            rerouted_mode[0],
            bounced[0],
        )
        return
    try:
        capture_run_screenshot.send(run_id)
    except Exception as e_exc:  # noqa: BLE001 - hero preview is advisory
        logger.debug("run_screenshot_enqueue_failed run_id=%s error=%s", run_id, e_exc)


def _attach_screenshot_to_pending(db, change: ChangeEvent, screenshot_path: str) -> int:
    """Point still-pending outbox payloads at a screenshot. Returns rows updated."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    pending = db.scalars(
        select(NotificationOutbox).where(
            NotificationOutbox.change_event_id == change.id,
            NotificationOutbox.status == OutboxStatus.PENDING.value,
        )
    ).all()
    for outbox in pending:
        payload = dict(outbox.payload or {})
        payload["screenshot_path"] = screenshot_path
        outbox.payload = payload
        flag_modified(outbox, "payload")
    db.commit()
    return len(pending)


@dramatiq.actor(queue_name="browser_checks", max_retries=2, time_limit=120_000)
def capture_alert_screenshot(change_event_id: str) -> None:
    """Capture a change-alert screenshot off the critical check path.

    Enqueued post-commit by the pipeline when ``screenshots_enabled`` is on,
    so a slow (~30s) Playwright capture never blocks HTTP check workers or
    notification queuing. Best-effort: failures are logged, never raised —
    the change notification was already queued without the attachment.
    """
    from uuid import UUID

    from app.services.storage import object_exists, put_bytes

    try:
        change_uuid = UUID(str(change_event_id))
    except ValueError:
        logger.warning("screenshot_bad_change_id change_id=%s", change_event_id)
        return

    with SessionLocal() as db:
        change = db.get(ChangeEvent, change_uuid)
        if change is None:
            logger.warning("screenshot_change_missing change_id=%s", change_event_id)
            return
        monitor = db.get(Monitor, change.monitor_id)
        if monitor is None:
            logger.warning("screenshot_monitor_missing change_id=%s", change_event_id)
            return
        if change.run_id is None:
            return
        screenshot_path = f"screenshots/{monitor.id}/{change.run_id}.png"
        if object_exists(screenshot_path):
            # Reuse an existing capture: for visual mode it is the compared
            # image; for other modes capture_run_screenshot may have already
            # stored the screenshot for this run.
            updated = _attach_screenshot_to_pending(db, change, screenshot_path)
            logger.info(
                "screenshot_reused change_id=%s outbox_updated=%s",
                change_event_id,
                updated,
            )
            return
        try:
            from app.services.visual import (
                MAX_SCREENSHOT_BYTES,
                MAX_SCREENSHOT_HEIGHT_PX,
                capture_screenshot,
                encode_bounded_screenshot,
            )

            # For visual monitors css_selector IS the clip region — honour it
            # so the attached screenshot matches the compared region. For other
            # modes css_selector means something else (a list selector or a
            # JSON path), so the full page is captured instead.
            clip = monitor.css_selector if monitor.mode == "visual" else None
            cap = capture_screenshot(
                monitor.url,
                timeout_seconds=30,
                full_page=True,
                clip_selector=clip,
                wait_selector=getattr(monitor, "wait_selector", None),
                ignore_selectors=getattr(monitor, "ignore_selectors", None),
                allow_public_assets=True,
                max_height_px=MAX_SCREENSHOT_HEIGHT_PX if monitor.mode != "visual" else None,
            )
            encoded = encode_bounded_screenshot(cap.png_bytes)
            if encoded is None:
                logger.info(
                    "screenshot_skipped_too_large monitor_id=%s change_id=%s raw_bytes=%s limit=%s",
                    monitor.id,
                    change_event_id,
                    len(cap.png_bytes),
                    MAX_SCREENSHOT_BYTES,
                )
                return
            shot_data, shot_content_type = encoded
            put_bytes(
                key=screenshot_path,
                data=shot_data,
                content_type=shot_content_type,
            )
        except Exception as exc:  # noqa: BLE001 - screenshot is advisory
            logger.warning(
                "screenshot_capture_failed monitor_id=%s change_id=%s error=%s",
                monitor.id,
                change_event_id,
                exc,
            )
            return
        # Stitch the attachment into still-pending outbox payloads so the
        # delivered notification carries the screenshot when it made it in
        # time; already-sent messages keep their original payload.
        updated = _attach_screenshot_to_pending(db, change, screenshot_path)
        logger.info(
            "screenshot_captured change_id=%s outbox_updated=%s",
            change_event_id,
            updated,
        )


@dramatiq.actor(queue_name="browser_checks", max_retries=2, time_limit=120_000)
def capture_run_screenshot(run_id: str) -> None:
    """Store a hero-preview screenshot for a finished non-visual browser run.

    The monitor page header shows ``screenshots/{monitor_id}/{run_id}.png``
    for the latest successful run when no brand hero exists — but nothing
    stored a run-keyed screenshot for ``page_content`` monitors (only visual
    runs and change-alert captures did). Enqueued after a browser-fetched run
    completes; runs off the critical path like :func:`capture_alert_screenshot`
    and is best-effort: failures are logged, never raised.
    """
    from uuid import UUID

    from app.models import MonitorRun
    from app.services.storage import object_exists, put_bytes

    try:
        run_uuid = UUID(str(run_id))
    except ValueError:
        logger.warning("screenshot_bad_run_id run_id=%s", run_id)
        return

    with SessionLocal() as db:
        run = db.get(MonitorRun, run_uuid)
        if run is None:
            logger.warning("screenshot_run_missing run_id=%s", run_id)
            return
        if run.status != RunStatus.SUCCEEDED.value:
            return
        monitor = db.get(Monitor, run.monitor_id)
        if monitor is None:
            logger.warning("screenshot_monitor_missing run_id=%s", run_id)
            return
        if monitor.mode == "visual" or not monitor.screenshots_enabled:
            return
        screenshot_path = f"screenshots/{monitor.id}/{run.id}.png"
        if object_exists(screenshot_path):
            return
        try:
            from app.services.visual import (
                MAX_SCREENSHOT_BYTES,
                MAX_SCREENSHOT_HEIGHT_PX,
                capture_screenshot,
                encode_bounded_screenshot,
            )

            cap = capture_screenshot(
                monitor.url,
                timeout_seconds=30,
                full_page=True,
                clip_selector=None,
                wait_selector=getattr(monitor, "wait_selector", None),
                ignore_selectors=getattr(monitor, "ignore_selectors", None),
                allow_public_assets=True,
                max_height_px=MAX_SCREENSHOT_HEIGHT_PX,
            )
            encoded = encode_bounded_screenshot(cap.png_bytes)
            if encoded is None:
                logger.info(
                    "run_screenshot_skipped_too_large monitor_id=%s run_id=%s raw_bytes=%s limit=%s",
                    monitor.id,
                    run.id,
                    len(cap.png_bytes),
                    MAX_SCREENSHOT_BYTES,
                )
                return
            shot_data, shot_content_type = encoded
            put_bytes(
                key=screenshot_path,
                data=shot_data,
                content_type=shot_content_type,
            )
            logger.info(
                "run_screenshot_captured monitor_id=%s run_id=%s",
                monitor.id,
                run.id,
            )
        except Exception as exc:  # noqa: BLE001 - screenshot is advisory
            logger.warning(
                "run_screenshot_capture_failed monitor_id=%s run_id=%s error=%s",
                monitor.id,
                run.id,
                exc,
            )
