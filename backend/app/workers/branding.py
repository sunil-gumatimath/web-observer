"""Background brand enrichment for monitors.

Brand discovery performs an outbound HTTP fetch to a user-supplied URL. Doing
that inline in ``POST /monitors`` stalled an API worker thread for the whole
fetch (up to the request timeout) on a path where the brand data is invisible
side-effect enrichment, so it runs here instead.
"""

from __future__ import annotations

import logging
import uuid

import dramatiq

from app.db import SessionLocal
from app.models import Monitor
from app.workers.broker import redis_broker  # noqa: F401

logger = logging.getLogger(__name__)


@dramatiq.actor(queue_name="http_checks", max_retries=2, time_limit=120_000)
def enrich_monitor_brand(monitor_id: str, capture_preview: bool = True) -> None:
    """Discover and re-host brand assets (logo/hero/title/description).

    Non-fatal by design: a slow, broken, or bot-walled page must never fail
    monitor creation or surface as an error to the user. Every step that can
    fail logs and returns, leaving ``monitor.brand`` untouched.

    ``capture_preview=False`` skips the Chromium screenshot (bulk imports would
    otherwise queue one browser launch per row); the monitor page captures one
    on demand when a site has no usable brand image.
    """
    monitor_found = True
    try:
        result = _enrich_brand_meta(monitor_id)
        if result is False:
            monitor_found = False
    finally:
        # Live page preview is rendered by the browser worker, off this queue.
        # Queued even when metadata discovery fails: a bot-walled or meta-less
        # page can still be rendered, and that is what "any brand" needs.
        # Skipped only when the monitor row itself was not found.
        if capture_preview and monitor_found:
            try:
                capture_brand_preview.send(monitor_id)
            except Exception as exc:  # noqa: BLE001 - optional enrichment
                logger.debug("brand_preview_enqueue_failed monitor_id=%s error=%s", monitor_id, exc)


def enqueue_brand_enrichment_for(monitor_ids: list[str], *, capture_preview: bool = True) -> None:
    """Queue brand enrichment for freshly created/re-pointed monitors. Never raises."""
    for monitor_id in monitor_ids:
        try:
            enrich_monitor_brand.send(str(monitor_id), capture_preview)
        except Exception as exc:  # noqa: BLE001 - brand is optional enrichment
            logger.warning("brand_enrich_enqueue_failed monitor_id=%s error=%s", monitor_id, exc)


def _enrich_brand_meta(monitor_id: str) -> bool:
    from app.services.branding import (
        delete_superseded_brand_assets,
        fetch_brand_info,
        store_brand_assets,
    )

    with SessionLocal() as db:
        monitor = db.get(Monitor, uuid.UUID(monitor_id))
        if monitor is None:
            logger.warning("brand_enrich_missing monitor_id=%s", monitor_id)
            return False

        try:
            meta = fetch_brand_info(monitor.url, backfill_homepage=True)
        except Exception as exc:  # noqa: BLE001 - optional enrichment
            logger.warning("brand_enrich_fetch_failed monitor_id=%s error=%s", monitor_id, exc)
            return True

        if not (meta.title or meta.description or meta.logo_candidates or meta.hero_candidates):
            logger.info("brand_enrich_no_meta monitor_id=%s", monitor_id)
            return True

        # Lock the row before reading the brand again: two enrichment jobs (or a
        # preview backfill) can overlap, and each upload gets its own keys. The
        # lock makes the second job see the first job's committed dict, so its
        # cleanup collects the uploads the first job left unreferenced.
        try:
            db.refresh(monitor, with_for_update=True)
        except Exception as exc:  # noqa: BLE001 - optional enrichment
            db.rollback()
            logger.warning("brand_enrich_lock_failed monitor_id=%s error=%s", monitor_id, exc)
            return True

        previous_brand = dict(monitor.brand or {})
        new_brand: dict | None = None
        try:
            new_brand = store_brand_assets(monitor, meta)
            monitor.brand = new_brand
            db.commit()
        except Exception as exc:  # noqa: BLE001 - optional enrichment
            db.rollback()
            if new_brand is not None:
                delete_superseded_brand_assets(new_brand, previous_brand)
            logger.warning("brand_enrich_store_failed monitor_id=%s error=%s", monitor_id, exc)
            return True

        delete_superseded_brand_assets(previous_brand, new_brand)
        logger.info("brand_enrich_done monitor_id=%s", monitor_id)
        return True


@dramatiq.actor(queue_name="browser_checks", max_retries=1, time_limit=120_000)
def capture_brand_preview(monitor_id: str) -> None:
    """Capture a live screenshot of the monitored page for the dashboard banner.

    Best-effort: bot-walled, slow or blocked pages log and return, leaving the
    existing hero/logo preview in place. Also backfills title/description/logo/hero
    from the rendered DOM when plain-HTTP discovery missed them (e.g. SPAs or
    sites that block plain HTTP requests).
    """
    from datetime import UTC, datetime

    from sqlalchemy import select

    from app.services.branding import (
        delete_superseded_brand_assets,
        store_brand_assets,
        store_live_preview_with_meta,
    )

    try:
        monitor_uuid = uuid.UUID(monitor_id)
    except ValueError:
        logger.warning("brand_preview_bad_id monitor_id=%s", monitor_id)
        return

    # Short session: don't hold a DB transaction open during the browser run.
    with SessionLocal() as db:
        monitor = db.get(Monitor, monitor_uuid)
        if monitor is None:
            logger.warning("brand_preview_missing monitor_id=%s", monitor_id)
            return
        monitor_id_str = str(monitor.id)
        url = monitor.url
        mode = monitor.mode

    try:
        key, rendered_meta = store_live_preview_with_meta(monitor_uuid, url, mode=mode)
    except Exception as exc:  # noqa: BLE001 - optional enrichment
        logger.warning("brand_preview_capture_failed monitor_id=%s error=%s", monitor_id_str, exc)
        return
    if key is None:
        return

    with SessionLocal() as db:
        monitor = db.scalar(select(Monitor).where(Monitor.id == monitor_uuid).with_for_update())
        if monitor is None or monitor.url != url:
            delete_superseded_brand_assets({"preview_path": key}, None)
            return
        previous_brand = dict(monitor.brand or {})
        current_brand = dict(previous_brand)
        needs_meta_backfill = rendered_meta is not None and (
            not current_brand.get("title")
            or (not current_brand.get("description") and bool(rendered_meta.description))
            or not current_brand.get("logo_path")
            or (not current_brand.get("hero_path") and bool(rendered_meta.hero_candidates))
        )
        if needs_meta_backfill and rendered_meta is not None:
            from dataclasses import replace

            # Skip downloading/uploading assets we will keep from previous_brand so a
            # backfill never overwrites or deletes a concurrent refresh's shared key.
            backfill_meta = replace(
                rendered_meta,
                logo_candidates=(
                    [] if current_brand.get("logo_path") else rendered_meta.logo_candidates
                ),
                hero_candidates=(
                    [] if current_brand.get("hero_path") else rendered_meta.hero_candidates
                ),
            )
            try:
                updated_brand = store_brand_assets(monitor, backfill_meta)
                merged_brand = {**current_brand}
                if not merged_brand.get("title") and updated_brand.get("title"):
                    merged_brand["title"] = updated_brand["title"]
                if not merged_brand.get("description") and updated_brand.get("description"):
                    merged_brand["description"] = updated_brand["description"]
                if not merged_brand.get("logo_path") and updated_brand.get("logo_path"):
                    merged_brand["logo_path"] = updated_brand["logo_path"]
                    merged_brand["logo_url"] = updated_brand.get("logo_url")
                if not merged_brand.get("hero_path") and updated_brand.get("hero_path"):
                    merged_brand["hero_path"] = updated_brand["hero_path"]
                    merged_brand["hero_url"] = updated_brand.get("hero_url")
                current_brand = merged_brand
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "brand_preview_meta_backfill_failed monitor_id=%s error=%s", monitor_id_str, exc
                )
        # Assign a new dict so SQLAlchemy detects the JSONB change.
        final_brand = {
            **current_brand,
            "preview_path": key,
            "preview_at": datetime.now(UTC).isoformat(),
        }
        try:
            monitor.brand = final_brand
            db.commit()
        except Exception:
            db.rollback()
            delete_superseded_brand_assets(final_brand, previous_brand)
            raise
        delete_superseded_brand_assets(previous_brand, final_brand)
    logger.info("brand_preview_done monitor_id=%s", monitor_id)
