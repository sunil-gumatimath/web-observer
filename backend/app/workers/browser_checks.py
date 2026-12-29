"""Browser (Playwright) check worker — separate queue and capacity."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import dramatiq
from redis.exceptions import RedisError, ResponseError

from app.config import get_settings
from app.db import SessionLocal
from app.models import ChangeEvent, Monitor, NotificationOutbox, Workspace
from app.models.entities import OutboxStatus, RunStatus, needs_browser
from app.services.browser_fetch import fetch_url_browser
from app.services.domain_guard import _redis
from app.services.fetcher import FetchResult
from app.workers.broker import redis_broker  # noqa: F401
from app.workers.run_guard import execute_monitored_run, requeue_misrouted_run

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
settings = get_settings()


@dramatiq.actor(queue_name="browser_checks", max_retries=2, time_limit=180_000)
def run_browser_check(run_id: str) -> None:
    """Execute a JS-required or visual monitor run with Playwright."""

    rerouted_mode: list[str | None] = [None]
    bounced: list[bool] = [False]
    wants_screenshot: list[bool] = [False]
    fetch_completed: list[bool] = [False]

    def _pre_run_hook(monitor, run, db):
        rerouted_mode[0] = monitor.mode
        # Defense-in-depth: the queue is derived from the mode (needs_browser),
        # so a monitor that does not need Playwright — a plain-HTTP mode, or one
        # whose js_required was switched off after this message was queued —
        # must not launch Chromium or charge the browser quota here.
        if not needs_browser(monitor):
            from app.workers.checks import run_http_check

            bounced[0] = True
            requeue_misrouted_run(db, run, run_http_check, run_id)
            return True

        from app.services.pipeline import monitor_uses_custom_request

        if needs_browser(monitor) and monitor_uses_custom_request(monitor):
            from app.workers.run_guard import fail_run

            fail_run(
                db,
                run,
                "invalid_request",
                "Custom HTTP method, request body, or request headers are not supported with JavaScript rendering.",
                from_statuses=(
                    RunStatus.SCHEDULED.value,
                    RunStatus.QUEUED.value,
                    RunStatus.RUNNING.value,
                ),
            )
            return True

        wants_screenshot[0] = monitor.mode != "visual" and bool(
            getattr(monitor, "screenshots_enabled", False)
        )

        # Daily browser-check quota per workspace, charged ONCE per run — not
        # once per message execution. Dramatiq is at-least-once, so a plain
        # INCR would burn quota for every retry of the same run; a per-run
        # receipt key makes the reservation idempotent.
        from app.services.plans import PLANS, get_plan

        workspace = db.get(Workspace, monitor.workspace_id)
        if workspace is not None:
            limit = get_plan(workspace).max_browser_checks_per_day
        else:
            limit = PLANS["free"].max_browser_checks_per_day
        day = datetime.now(UTC).strftime("%Y%m%d")
        bkey = f"browser_quota:{monitor.workspace_id}:{day}"
        rkey = f"browser_quota_run:{run.id}"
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
        if cur == 1 or redis.call('TTL', KEYS[1]) < 0 then
            redis.call('EXPIRE', KEYS[1], ARGV[1])
        end
        redis.call('SET', KEYS[2], '1', 'EX', ARGV[1])
        return cur
        """
        used_lua = True
        try:
            r = _redis()
            try:
                cur = int(str(r.eval(lua, 2, bkey, rkey, "86400", str(limit))))
            except ResponseError:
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
                if cur > 1:
                    ttl = int(str(r.ttl(bkey)))
                    if ttl < 0:
                        r.expire(bkey, 86_400)
                if cur <= limit:
                    r.set(rkey, "1", ex=86_400)
        except RedisError as exc:
            logger.warning("browser_quota_redis_failed run_id=%s error=%s", run_id, exc)
            return False
        if cur and cur > limit:
            # The Lua path rolls back atomically before setting the receipt;
            # only the non-Lua fallback needs Python-side rollback.
            if not used_lua:
                try:
                    r.decr(bkey)
                except Exception as decr_exc:  # noqa: BLE001
                    logger.debug("browser_quota_rollback_failed error=%s", decr_exc)
            wants_screenshot[0] = False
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
                    max_height_px=12_000,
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
                        from app.services.visual import (
                            MAX_SCREENSHOT_BYTES,
                            encode_bounded_screenshot,
                        )

                        encoded = encode_bounded_screenshot(capture.png_bytes)
                        if encoded is None:
                            logger.info(
                                "visual_screenshot_skipped_too_large monitor_id=%s run_id=%s raw_bytes=%s limit=%s",
                                monitor.id,
                                run_id,
                                len(capture.png_bytes),
                                MAX_SCREENSHOT_BYTES,
                            )
                        else:
                            shot_data, shot_content_type = encoded
                            put_bytes(
                                key=f"screenshots/{monitor.id}/{run_id}.png",
                                data=shot_data,
                                content_type=shot_content_type,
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
        fetch_completed[0] = True
        return result

    outcome = execute_monitored_run(
        run_id,
        _fetch,
        pre_run_hook=_pre_run_hook,
        worker_label="browser_check",
    )
    run_succeeded = fetch_completed[0] if outcome is None else bool(outcome)

    # Best-effort preview screenshot for finished runs with screenshots_enabled.
    # Skipped for visual monitors (capture runs inline), disabled screenshots,
    # failed runs (including post-fetch pipeline/storage errors), and runs
    # bounced back to the HTTP queue.
    if (
        bounced[0]
        or rerouted_mode[0] is None
        or rerouted_mode[0] == "visual"
        or not wants_screenshot[0]
        or not run_succeeded
    ):
        logger.debug(
            "run_screenshot_skipped rerouted_mode=%s bounced=%s wants_screenshot=%s run_succeeded=%s",
            rerouted_mode[0],
            bounced[0],
            wants_screenshot[0],
            run_succeeded,
        )
        return
    # Skip hero preview if a non-noise ChangeEvent already enqueued capture_alert_screenshot.
    try:
        from uuid import UUID

        from sqlalchemy import select

        run_uuid = UUID(str(run_id))
        with SessionLocal() as db:
            alert_change_id = db.scalar(
                select(ChangeEvent.id)
                .where(
                    ChangeEvent.run_id == run_uuid,
                    ChangeEvent.is_noise.is_(False),
                )
                .limit(1)
            )
        if alert_change_id is not None:
            logger.debug("run_screenshot_skipped_alert_exists run_id=%s", run_id)
            return
    except Exception as chk_exc:  # noqa: BLE001 - best-effort dedup
        logger.debug("run_screenshot_dedup_check_failed run_id=%s error=%s", run_id, chk_exc)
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


def _capture_and_store_screenshot(
    monitor: Monitor,
    *,
    screenshot_path: str,
    clip_selector: str | None,
    max_height_px: int | None,
    context_label: str,
    context_id: str,
    log_prefix: str = "",
) -> bool:
    from app.services.storage import put_bytes

    try:
        from app.services.visual import (
            MAX_SCREENSHOT_BYTES,
            capture_screenshot,
            encode_bounded_screenshot,
        )

        cap = capture_screenshot(
            monitor.url,
            timeout_seconds=30,
            full_page=True,
            clip_selector=clip_selector,
            wait_selector=getattr(monitor, "wait_selector", None),
            ignore_selectors=getattr(monitor, "ignore_selectors", None),
            allow_public_assets=True,
            max_height_px=max_height_px,
        )
        encoded = encode_bounded_screenshot(cap.png_bytes)
        if encoded is None:
            logger.info(
                "%sscreenshot_skipped_too_large monitor_id=%s %s=%s raw_bytes=%s limit=%s",
                log_prefix,
                monitor.id,
                context_label,
                context_id,
                len(cap.png_bytes),
                MAX_SCREENSHOT_BYTES,
            )
            return False
        shot_data, shot_content_type = encoded
        put_bytes(key=screenshot_path, data=shot_data, content_type=shot_content_type)
        return True
    except Exception as exc:  # noqa: BLE001 - screenshot is advisory
        logger.warning(
            "%sscreenshot_capture_failed monitor_id=%s %s=%s error=%s",
            log_prefix,
            monitor.id,
            context_label,
            context_id,
            exc,
        )
        return False


@dramatiq.actor(queue_name="browser_checks", max_retries=2, time_limit=120_000)
def capture_alert_screenshot(change_event_id: str) -> None:
    """Capture a change-alert screenshot off the critical check path.

    Enqueued post-commit by the pipeline when ``screenshots_enabled`` is on,
    so a slow (~30s) Playwright capture never blocks HTTP check workers or
    notification queuing. Best-effort: failures are logged, never raised —
    the change notification was already queued without the attachment.
    """
    from uuid import UUID

    from app.services.storage import object_exists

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
        if getattr(change, "is_noise", False):
            logger.debug("screenshot_skipped_noise change_id=%s", change_event_id)
            return
        monitor = db.get(Monitor, change.monitor_id)
        if monitor is None:
            logger.warning("screenshot_monitor_missing change_id=%s", change_event_id)
            return
        if change.run_id is None:
            return
        screenshot_path = f"screenshots/{monitor.id}/{change.run_id}.png"
        try:
            already_stored = object_exists(screenshot_path)
        except Exception as exc:  # noqa: BLE001 - best-effort screenshot check
            logger.warning(
                "screenshot_exists_check_failed change_id=%s error=%s",
                change_event_id,
                exc,
            )
            already_stored = False
        if already_stored:
            updated = _attach_screenshot_to_pending(db, change, screenshot_path)
            logger.info(
                "screenshot_reused change_id=%s outbox_updated=%s",
                change_event_id,
                updated,
            )
            return
        from app.services.visual import MAX_SCREENSHOT_HEIGHT_PX

        clip = monitor.css_selector if monitor.mode == "visual" else None
        max_h = MAX_SCREENSHOT_HEIGHT_PX if monitor.mode != "visual" else None
        if _capture_and_store_screenshot(
            monitor,
            screenshot_path=screenshot_path,
            clip_selector=clip,
            max_height_px=max_h,
            context_label="change_id",
            context_id=str(change_event_id),
        ):
            updated = _attach_screenshot_to_pending(db, change, screenshot_path)
            logger.info(
                "screenshot_captured change_id=%s outbox_updated=%s",
                change_event_id,
                updated,
            )


@dramatiq.actor(queue_name="browser_checks", max_retries=2, time_limit=120_000)
def capture_run_screenshot(run_id: str) -> None:
    """Store a hero-preview screenshot for a finished non-visual browser run."""
    from uuid import UUID

    from app.models import MonitorRun
    from app.services.storage import object_exists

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
        try:
            already_stored = object_exists(screenshot_path)
        except Exception as exc:  # noqa: BLE001 - best-effort screenshot check
            logger.warning("run_screenshot_exists_check_failed run_id=%s error=%s", run_id, exc)
            return
        if already_stored:
            return
        from app.services.visual import MAX_SCREENSHOT_HEIGHT_PX

        if _capture_and_store_screenshot(
            monitor,
            screenshot_path=screenshot_path,
            clip_selector=None,
            max_height_px=MAX_SCREENSHOT_HEIGHT_PX,
            context_label="run_id",
            context_id=str(run.id),
            log_prefix="run_",
        ):
            logger.info("run_screenshot_captured monitor_id=%s run_id=%s", monitor.id, run.id)
