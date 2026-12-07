"""Core check pipeline: given fetch result, update baseline/change/outbox."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.models import (
    ChangeEvent,
    Monitor,
    MonitorRun,
    NotificationChannel,
    NotificationOutbox,
    Snapshot,
    Workspace,
)
from app.models.entities import (
    EMPTY_LIST_IS_CHANGE_MODES,
    LIST_DIFF_MODES,
    PLAIN_HTTP_MODES,
    VALUE_MODES,
    MonitorMode,
    OutboxStatus,
    RunStatus,
)
from app.services import context_dev
from app.services.ai_summary import (
    TRIAGE_MARKER,
    AIEnrichment,
    apply_triage_reason,
    enrich_change,
    format_conditional_summary,
    workspace_llm_config,
)
from app.services.diffing import short_summary, unified_diff
from app.services.extract import (
    ExtractionError,
    content_hash,
    extract_main_markdown,
    extract_markdown,
    extract_price,
    extract_selector_markdown,
)
from app.services.fetcher import FetchResult
from app.services.storage import StorageError, get_bytes, put_bytes, snapshot_object_key
from app.services.structured import (
    diff_lists,
    extract_html_list,
    extract_json_field,
    items_from_normalized,
    list_to_normalized,
)
from app.services.usage import add_storage_bytes, increment_ai_tokens, increment_checks

logger = logging.getLogger(__name__)

# Bumped whenever extraction behavior changes; logged per-run so a stale worker
# process serving old code is immediately visible in logs.
EXTRACT_CODE_VERSION = "2026-08-25.2-maincontent"

MODE_PRODUCT_PRICE = MonitorMode.PRODUCT_PRICE.value

# Synthetic normalized text recorded when a product_price monitor's page no
# longer contains any price. Treated as content ("price removed") rather than
# a failed run, provided a baseline already exists.
PRICE_REMOVED_MARKER = "(price removed)"
JSON_FIELD_MISSING_MARKER = "(field missing)"

# Length cap applied to the Snapshot.normalized_text DB preview (full text goes
# to object storage). Generous cap (50k chars ~8k words) guarantees that in cloud/Postgres
# deployments, the complete content is preserved without relying exclusively on local disk.
SNAPSHOT_DB_PREVIEW_CHARS = 50_000


@dataclass
class PipelineResult:
    status: str
    content_hash: str | None = None
    change_event_id: uuid.UUID | None = None
    outbox_ids: list[uuid.UUID] | None = None
    error_code: str | None = None
    error_message: str | None = None
    is_baseline: bool = False
    unchanged: bool = False


def monitor_uses_custom_request(monitor: object) -> bool:
    """Return True when a monitor uses custom HTTP method, body, or headers."""
    method = str(getattr(monitor, "http_method", "GET") or "GET").strip().upper()
    if method != "GET":
        return True
    if getattr(monitor, "request_body", None) is not None and method == "POST":
        return True
    if getattr(monitor, "request_headers_ciphertext", None):
        return True
    get_hdrs = getattr(monitor, "get_request_headers", None)
    return bool(callable(get_hdrs) and get_hdrs())


def extract_normalized(
    monitor: Monitor,
    result: FetchResult,
    *,
    _include_rss_identity: bool = False,
) -> tuple[str, list[str] | None]:
    """Return ``(normalized_text, parsed_list_items_or_none)``.

    For ``site_links``/``list_items`` modes *items* carries the parsed item
    list so change detection never has to re-parse the freshly fetched page.
    """
    mode = monitor.mode
    ignore_selectors = [str(s) for s in (monitor.ignore_selectors or [])]
    ignore_regexes = [str(s) for s in (monitor.ignore_regexes or [])]

    if mode == MODE_PRODUCT_PRICE:
        if result.content_type and "provider=context_dev" in result.content_type:
            return (result.text or "").strip(), None
        track_stock = bool((getattr(monitor, "alert_config", None) or {}).get("track_stock"))
        uses_custom_request = monitor_uses_custom_request(monitor)
        # A user-supplied price selector / ignore list exists to scope *where*
        # on the page the price is read (e.g. avoid a cross-sell widget).
        # Stock tracking and custom HTTP requests (POST/headers) also cannot be
        # reproduced by the Context.dev structured-price GET shortcut.
        has_price_scope = bool((monitor.css_selector or "").strip()) or bool(ignore_selectors)
        if (
            context_dev.is_configured()
            and not has_price_scope
            and not track_stock
            and not uses_custom_request
        ):
            try:
                return (
                    context_dev.scrape_product_price(
                        monitor.url,
                        timeout_seconds=monitor.timeout_seconds,
                    ),
                    None,
                )
            except Exception as exc:  # noqa: BLE001 - provider is best-effort
                logger.warning(
                    "product_price_provider_failed monitor_id=%s error=%s; using local extraction",
                    monitor.id,
                    exc,
                )
        try:
            return (
                extract_price(
                    result.text,
                    css_selector=monitor.css_selector,
                    ignore_selectors=ignore_selectors,
                    track_stock=track_stock,
                ),
                None,
            )
        except ExtractionError:
            # Local (selector-scoped) extraction found nothing. Without a scope
            # that is the real answer ("price removed"). With a scope, give the
            # structured provider one chance before giving up unless stock
            # tracking or custom HTTP request semantics are active.
            if (
                not has_price_scope
                or track_stock
                or uses_custom_request
                or not context_dev.is_configured()
            ):
                raise
            try:
                return (
                    context_dev.scrape_product_price(
                        monitor.url,
                        timeout_seconds=monitor.timeout_seconds,
                    ),
                    None,
                )
            except Exception as exc:  # noqa: BLE001 - provider is best-effort
                logger.warning(
                    "product_price_provider_fallback_failed monitor_id=%s error=%s",
                    monitor.id,
                    exc,
                )
                raise

    if mode == "site_links":
        urls = [u.strip() for u in result.text.splitlines() if u.strip()]
        return list_to_normalized(urls), urls

    if mode == "list_items":
        if not monitor.css_selector:
            raise ExtractionError(
                "extraction_failed",
                "css_selector is required for list_items monitors",
            )
        items = extract_html_list(
            result.text, monitor.css_selector, ignore_selectors=ignore_selectors
        )
        return list_to_normalized(items), items

    if mode == MonitorMode.JSON_FIELD.value:
        # css_selector doubles as the JSONPath-style field query for this
        # mode (e.g. "$.data.price") — no extra DB column needed.
        path = (monitor.css_selector or "").strip()
        if not path:
            raise ExtractionError(
                "extraction_failed",
                "css_selector is required for json_field monitors (a JSON path like $.data.price)",
            )
        return extract_json_field(result.text, path), None

    if mode == "rss_feed":
        from app.services.rss import extract_rss_items

        items = extract_rss_items(result.text, include_identity=_include_rss_identity)
        return list_to_normalized(items), items

    if mode == "readme":
        # README mode: result.text is already markdown from the readme
        # fetcher. Normalize it with the markdown-aware variant so
        # paragraph breaks, nested lists and code indentation survive
        # (plain normalize_text would flatten them).
        from app.services.extract import normalize_markdown_text

        return normalize_markdown_text(result.text), None

    if mode == "visual":
        return (result.text or "").strip(), None

    if mode == "security_scan":
        facts = [line.strip() for line in (result.text or "").splitlines() if line.strip()]
        return list_to_normalized(facts), facts

    if mode == MonitorMode.HTML_META.value:
        from app.services.html_meta import extract_html_meta_items

        items = extract_html_meta_items(result.text, result.final_url or monitor.url)
        return list_to_normalized(items), items

    # page_content (default): a provider-fetched page is already cleaned
    # Markdown — re-parsing it as HTML would collapse its block structure.
    if mode == "page_content" and result.provider_markdown is not None:
        from app.services.extract import apply_ignore_regexes, normalize_markdown_text

        return (
            apply_ignore_regexes(
                normalize_markdown_text(result.provider_markdown),
                ignore_regexes,
                preserve_markdown=True,
            ),
            None,
        )

    page_selector = (monitor.css_selector or "").strip()
    if page_selector:
        text = extract_selector_markdown(
            result.text,
            page_selector,
            ignore_selectors=ignore_selectors,
            ignore_regexes=ignore_regexes,
        )
        logger.info(
            "page_content_extract path=selector code=%s len=%s",
            EXTRACT_CODE_VERSION,
            len(text),
        )
        return text, None

    from app.services.extract import extract_plain_text, is_plain_text_content_type

    if is_plain_text_content_type(result.content_type):
        text = extract_plain_text(result.text, ignore_regexes=ignore_regexes)
        logger.info(
            "page_content_extract path=plain_text code=%s len=%s",
            EXTRACT_CODE_VERSION,
            len(text),
        )
        return text, None

    # page_content (default): main content as markdown when detectable
    # (webdog `useMainContentOnly` parity — strips nav/boilerplate), falling
    # back to whole-body markdown for pages where detection fails.
    main = extract_main_markdown(
        result.text,
        base_url=result.final_url or monitor.url,
        ignore_selectors=ignore_selectors,
        ignore_regexes=ignore_regexes,
    )
    if main is not None:
        logger.info(
            "page_content_extract path=main code=%s len=%s",
            EXTRACT_CODE_VERSION,
            len(main),
        )
        return main, None
    text = extract_markdown(
        result.text,
        ignore_selectors=ignore_selectors,
        ignore_regexes=ignore_regexes,
    )
    logger.info(
        "page_content_extract path=fallback code=%s len=%s",
        EXTRACT_CODE_VERSION,
        len(text),
    )
    return text, None


@dataclass
class _ChangeContext:
    """Mutable context passed between pipeline sub-steps."""

    prev_run: MonitorRun | None = None
    prev_snapshot_id: uuid.UUID | None = None
    prev_hash: str | None = None
    prev_text: str = ""
    summary: str = ""
    diff_text: str = ""
    enrichment: AIEnrichment | None = None  # Enrichment from ai_summary
    suppressed_reason: str | None = None  # conditional threshold suppression


# ---------------------------------------------------------------------------
# Step 1 – extract content, store raw snapshot, create Snapshot row
# ---------------------------------------------------------------------------


def has_previous_success(db: Session, monitor: Monitor) -> bool:
    """True when this monitor/config_version already has a succeeded run.

    Public because the workers use the same answer: a vanished target (an
    emptied sitemap, a clip region that no longer exists) is a *change* only
    once a baseline exists to differ from.
    """
    return (
        db.scalar(
            select(MonitorRun.id)
            .where(
                MonitorRun.monitor_id == monitor.id,
                MonitorRun.status == RunStatus.SUCCEEDED.value,
                MonitorRun.config_version == monitor.config_version,
            )
            .limit(1)
        )
        is not None
    )


def _is_price_removal(db: Session, monitor: Monitor, error_code: str) -> bool:
    """A vanished price counts as a content change once a baseline exists.

    Kept boolean-operator-free so the ``no-boolean-in-except`` lint rule does
    not fire on callers that use it from inside an ``except`` clause.
    """
    if error_code != "price_not_found":
        return False
    if monitor.mode != MODE_PRODUCT_PRICE:
        return False
    return has_previous_success(db, monitor)


# Extraction error codes that mean "the list is empty now", not "the check
# broke": a list_items selector that matches nothing, or a feed that parses but
# publishes no entries.
_LIST_REMOVAL_CODES: frozenset[str] = frozenset({"selector_not_found", "no_items"})


def _is_list_removal(db: Session, monitor: Monitor, error_code: str) -> bool:
    """An emptied list counts as a change once a baseline exists.

    Covers a ``list_items`` selector that no longer matches
    (``selector_not_found``) and an RSS/Atom feed that parses but publishes
    zero entries (``no_items``): both are readable results ("everything was
    removed"), not broken checks. Kept boolean-operator-free so the
    ``no-boolean-in-except`` lint rule does not fire on callers that use it
    from inside an ``except`` clause.
    """
    if error_code not in _LIST_REMOVAL_CODES:
        return False
    if monitor.mode not in EMPTY_LIST_IS_CHANGE_MODES:
        return False
    return has_previous_success(db, monitor)


def _is_json_field_removal(db: Session, monitor: Monitor, error_code: str) -> bool:
    if error_code != "selector_not_found":
        return False
    if monitor.mode != MonitorMode.JSON_FIELD.value:
        return False
    return has_previous_success(db, monitor)


def _mode_summary(mode: str, prev_text: str, new_text: str) -> str:
    """Deterministic change summary, tailored to the monitor mode.

    Value modes get an explicit old -> new rendering so the price or field
    value is visible in the alert body even when no LLM summary is available.
    Every other mode falls back to the generic text summary.
    """
    if mode == MODE_PRODUCT_PRICE:
        old = (prev_text or "").strip()
        new = (new_text or "").strip()
        if old and new:
            return f"Price changed: {old} -> {new}"
        return f"Price changed: {new or '(price removed)'}"
    if mode == MonitorMode.JSON_FIELD.value:
        old = (prev_text or "").strip()
        new = (new_text or "").strip()
        if old or new:
            return f"Value changed: {old or '(empty)'} -> {new or '(empty)'}"
        return "Value changed: (empty)"
    return short_summary(prev_text, new_text)


def _extract_and_store_snapshot(
    db: Session,
    monitor: Monitor,
    run: MonitorRun,
    result: FetchResult,
    store_raw: bool,
) -> tuple[Snapshot | None, str, str, list[str] | None, PipelineResult | None]:
    """Extract text, hash it, persist raw bytes and Snapshot row.

    Returns ``(snapshot, normalized_text, content_hash, list_items, error)``.
    When the fifth element is not *None* the caller should return it
    immediately (extraction failed or HTTP error).
    """
    if result.status_code >= 400:
        error_code = "http_client_error" if result.status_code < 500 else "http_server_error"
        error_message = f"HTTP {result.status_code}"
        # Fenced write: never blind-write FAILED over a run the reaper already
        # claimed while this check was in flight.
        from app.workers.run_guard import fail_run

        fail_run(
            db,
            run,
            error_code,
            error_message,
            http_status=result.status_code,
            latency_ms=result.latency_ms,
        )
        return (
            None,
            "",
            "",
            None,
            PipelineResult(
                status=RunStatus.FAILED.value,
                error_code=error_code,
                error_message=error_message,
            ),
        )

    try:
        normalized, items = extract_normalized(monitor, result, _include_rss_identity=True)
    except ExtractionError as exc:
        # A vanished price is a *change* ("price removed"), not a broken check
        # — but only once a baseline exists to differ from; otherwise there is
        # nothing established to monitor yet and the run stays failed.
        # NOTE: keep boolean operators out of this handler (no-boolean-in-except).
        if _is_price_removal(db, monitor, exc.code):
            normalized = PRICE_REMOVED_MARKER
            items = None
        elif _is_list_removal(db, monitor, exc.code):
            normalized = ""
            items = []
        elif _is_json_field_removal(db, monitor, exc.code):
            normalized = JSON_FIELD_MISSING_MARKER
            items = None
        else:
            error_code = exc.code
            error_message = str(exc)
            from app.workers.run_guard import fail_run

            fail_run(
                db,
                run,
                error_code,
                error_message,
                http_status=result.status_code,
                latency_ms=result.latency_ms,
            )
            return (
                None,
                "",
                "",
                None,
                PipelineResult(
                    status=RunStatus.FAILED.value,
                    error_code=error_code,
                    error_message=error_message,
                ),
            )

    empty_list_after_baseline = (
        monitor.mode in EMPTY_LIST_IS_CHANGE_MODES
        and items == []
        and has_previous_success(db, monitor)
    )
    json_empty_string = monitor.mode == MonitorMode.JSON_FIELD.value
    if not normalized and not empty_list_after_baseline and not json_empty_string:
        # SPA hint: page has substantial HTML with script but extraction produced nothing
        # and monitor is not using JS rendering – suggest enabling js_required.
        html_text = result.text or ""
        is_spa_hint = (
            "<script" in html_text.lower()
            and len(html_text) > 500
            and not getattr(monitor, "js_required", False)
            and monitor.mode not in PLAIN_HTTP_MODES
        )
        if is_spa_hint:
            error_code = "js_required_hint"
            error_message = (
                "Extracted content was empty — page appears to require JavaScript rendering; "
                "try enabling 'JavaScript rendering required' on this monitor."
            )
        else:
            error_code = "extraction_failed"
            error_message = "Extracted content was empty"
        from app.workers.run_guard import fail_run

        fail_run(
            db,
            run,
            error_code,
            error_message,
            http_status=result.status_code,
            latency_ms=result.latency_ms,
        )
        return (
            None,
            "",
            "",
            None,
            PipelineResult(
                status=RunStatus.FAILED.value,
                error_code=error_code,
                error_message=error_message,
            ),
        )

    # List modes are compared as sets; preserve their display order in the
    # snapshot while making the fast-path hash use the same set semantics.
    digest_text = (
        "\n".join(sorted(set(items)))
        if monitor.mode in LIST_DIFF_MODES and items is not None
        else normalized
    )
    digest = content_hash(digest_text)
    object_key: str | None = None
    text_key: str | None = None
    ct = result.content_type
    if store_raw:
        try:
            object_key = snapshot_object_key(
                workspace_id=monitor.workspace_id,
                monitor_id=monitor.id,
                run_id=run.id,
            )
            # use extension-friendly key for images
            if ct and "image" in ct:
                object_key = object_key.rsplit(".", 1)[0] + ".png"
            put_bytes(
                key=object_key,
                data=result.content,
                content_type=ct or "text/html; charset=utf-8",
            )
            if ct and "image" in ct:
                try:
                    put_bytes(
                        key=f"screenshots/{monitor.id}/{run.id}.png",
                        data=result.content,
                        content_type="image/png",
                    )
                except Exception as s_exc:
                    logger.debug("snapshot_screenshot_key_failed error=%s", s_exc)
            add_storage_bytes(db, monitor.workspace_id, nbytes=len(result.content))
        except StorageError as exc:
            logger.warning("snapshot_storage_failed run_id=%s error=%s", run.id, exc)
            object_key = None

        # Store full normalized text in object storage
        try:
            text_key = (
                object_key + ".norm.txt"
                if object_key
                else snapshot_object_key(
                    workspace_id=monitor.workspace_id,
                    monitor_id=monitor.id,
                    run_id=run.id,
                )
                + ".norm.txt"
            )
            put_bytes(
                key=text_key,
                data=normalized.encode("utf-8"),
                content_type="text/plain; charset=utf-8",
            )
        except StorageError as exc:
            logger.warning("snapshot_text_storage_failed run_id=%s error=%s", run.id, exc)
            text_key = None

    # Store up to SNAPSHOT_DB_PREVIEW_CHARS in the Postgres column to prevent truncated captures
    db_normalized = normalized[:SNAPSHOT_DB_PREVIEW_CHARS] if normalized else ""
    parsed_value: float | None = None
    parsed_value_mode: str | None = monitor.mode if monitor.mode in VALUE_MODES else None
    if parsed_value_mode is not None and normalized:
        import math

        from app.services.conditional import parse_monitor_value

        val = parse_monitor_value(normalized, monitor.mode)
        if val is not None and math.isfinite(val):
            parsed_value = val

    snapshot = Snapshot(
        workspace_id=monitor.workspace_id,
        monitor_id=monitor.id,
        run_id=run.id,
        content_hash=digest,
        normalized_text=db_normalized,
        parsed_value=parsed_value,
        parsed_value_mode=parsed_value_mode,
        raw_object_key=object_key,
        text_object_key=text_key,
        content_type=ct,
        byte_size=len(result.content),
    )
    db.add(snapshot)
    db.flush()

    return snapshot, normalized, digest, items, None


# ---------------------------------------------------------------------------
# Step 2 – detect whether the content actually changed
# ---------------------------------------------------------------------------


def _detect_change(
    db: Session,
    monitor: Monitor,
    run: MonitorRun,
    snapshot: Snapshot,
    normalized: str,
    digest: str,
    result: FetchResult,
    items: list[str] | None,
    ctx: _ChangeContext,
) -> PipelineResult | None:
    """Compare against the previous successful run with the same config version.

    Populates *ctx* with ``prev_text``, ``summary``, ``diff_text`` when a
    real change is found and returns *None*.  Returns a ``PipelineResult``
    for baseline / unchanged cases (the caller should return it directly).
    """
    prev = db.scalar(
        select(MonitorRun)
        .where(
            MonitorRun.monitor_id == monitor.id,
            MonitorRun.status == RunStatus.SUCCEEDED.value,
            MonitorRun.config_version == monitor.config_version,
            MonitorRun.id != run.id,
        )
        .order_by(MonitorRun.finished_at.desc())
        .limit(1)
    )

    run.http_status = result.status_code
    run.latency_ms = result.latency_ms
    run.content_hash = digest
    run.snapshot_id = snapshot.id

    # Terminal status is also staged here — but ONLY on the paths that commit
    # below.  Staging it unconditionally (as this code once did) poisons the
    # *changed* path: the staged SUCCEEDED flushes inside apply_fetch_result
    # and its pre-commit reaper fence re-reads this run's own staged value,
    # concluding the run was "superseded" and rolling back the change.
    # Sickness symptom: run_fenced ... status=succeeded seconds after the run
    # started, followed by the reaper marking it "stuck in running".
    if prev is None or prev.content_hash is None:
        if not _finish_early_run(db, monitor, run):
            return _reaped_result(run)
        return PipelineResult(status=run.status, content_hash=digest, is_baseline=True)

    ctx.prev_run = prev
    ctx.prev_snapshot_id = prev.snapshot_id
    ctx.prev_hash = prev.content_hash

    # Visual: compare perceptual distance, not only exact hash
    prev_snapshot = db.get(Snapshot, prev.snapshot_id) if prev.snapshot_id else None
    prev_text = ""
    storage_miss = False
    if prev_snapshot:
        if prev_snapshot.text_object_key:
            from app.services.storage import get_bytes

            stored_bytes = get_bytes(prev_snapshot.text_object_key)
            if stored_bytes:
                prev_text = stored_bytes.decode("utf-8")
            else:
                # Object missing — fall back to DB preview (may be truncated to 500 chars).
                logger.warning(
                    "snapshot_text_storage_miss key=%s snapshot_id=%s falling_back_to_db_preview",
                    prev_snapshot.text_object_key,
                    prev_snapshot.id,
                )
                prev_text = prev_snapshot.normalized_text or ""
                storage_miss = True
        else:
            prev_text = prev_snapshot.normalized_text or ""
            storage_miss = True
            if prev_text and len(prev_text) >= 500:
                logger.info(
                    "snapshot_text_db_preview_only snapshot_id=%s len=%d "
                    "(full text may be truncated; diffs can be incomplete)",
                    prev_snapshot.id,
                    len(prev_text),
                )
    ctx.prev_text = prev_text

    # List snapshots are set-compared. Compare the recovered prior items too:
    # this keeps reorders quiet and avoids a one-time alert when adopting the
    # order-independent hash from an older baseline.
    lists_unchanged = False
    if monitor.mode in LIST_DIFF_MODES and items is not None:
        previous_items = items_from_normalized(prev_text)
        if monitor.mode == "rss_feed":
            previous_visible = {item.split("<!--mtw-id:", 1)[0] for item in previous_items}
            current_visible = {item.split("<!--mtw-id:", 1)[0] for item in items}
            lists_unchanged = previous_visible == current_visible
        else:
            lists_unchanged = set(previous_items) == set(items)

    if prev.content_hash == digest or lists_unchanged:
        if not _finish_early_run(db, monitor, run):
            return _reaped_result(run)
        return PipelineResult(status=run.status, content_hash=digest, unchanged=True)

    # Detect preview truncation: no text_object_key or storage miss, and DB preview indicates truncation
    preview_truncated = storage_miss and len(prev_text) >= SNAPSHOT_DB_PREVIEW_CHARS
    if monitor.mode == "visual":
        from app.config import get_settings
        from app.services.visual import visual_diff_summary

        settings = get_settings()
        ahash_threshold, phash_threshold = _visual_thresholds(monitor, settings)
        # A clip selector that stopped matching is captured as the missing-
        # region marker instead of failing the run; report it in words rather
        # than letting the hash comparison call the marker "unreadable".
        region_change = _visual_region_change(prev_text, normalized, monitor.css_selector)
        if region_change is not None:
            ctx.summary, ctx.diff_text = region_change
        else:
            v_summary, v_diff = visual_diff_summary(
                prev_text,
                normalized,
                threshold=ahash_threshold,
                phash_threshold=phash_threshold,
            )
            if "Visual similar" in v_summary:
                if not _finish_early_run(db, monitor, run):
                    return _reaped_result(run)
                return PipelineResult(status=run.status, content_hash=digest, unchanged=True)
            ctx.summary = v_summary
            ctx.diff_text = v_diff
    elif monitor.mode in LIST_DIFF_MODES:
        # When the previous snapshot's full text is missing (storage miss) and
        # only the truncated DB preview survives, reconstructing items from a
        # cut-off line would fabricate added/removed entries. Emit an honest
        # coarse summary instead of a lying item-level diff.
        if preview_truncated:
            logger.warning(
                "list_diff_degraded_to_summary monitor_id=%s snapshot_id=%s",
                monitor.id,
                prev_snapshot.id if prev_snapshot else None,
            )
            ctx.summary = "List changed (previous full list unavailable)"
            ctx.diff_text = "(item-level diff skipped: previous text truncated)"
        else:
            # *items* was parsed once during extraction; only the PREVIOUS
            # page's items need recovering from stored text (never re-fetched).
            ld = diff_lists(items_from_normalized(prev_text), items or [], mode=monitor.mode)
            ctx.summary = ld.summary
            ctx.diff_text = ld.as_text_diff()
    else:
        if preview_truncated:
            logger.warning(
                "page_content_diff_degraded monitor_id=%s snapshot_id=%s",
                monitor.id,
                prev_snapshot.id if prev_snapshot else None,
            )
            ctx.summary = (
                "Content changed (previous full content unavailable – diff limited to preview)"
            )
            ctx.diff_text = (
                unified_diff(prev_text, normalized)
                + "\n\n[note: previous content was truncated to preview; diff may be incomplete]"
            )
        else:
            ctx.diff_text = unified_diff(prev_text, normalized)
            ctx.summary = _mode_summary(monitor.mode, prev_text, normalized)

    # Conditional alert config: suppress insignificant changes (thresholds/regex)
    try:
        from app.services.conditional import should_alert

        _ok, _reason = should_alert(
            monitor,
            prev_text,
            normalized,
            items_before=items_from_normalized(prev_text)
            if monitor.mode in LIST_DIFF_MODES
            else None,
            items_after=items if monitor.mode in LIST_DIFF_MODES else None,
        )
        if not _ok:
            ctx.suppressed_reason = _reason
            logger.info("conditional_suppressed monitor_id=%s reason=%s", monitor.id, _reason)
    except Exception as exc:  # noqa: BLE001
        logger.warning("conditional_eval_failed monitor_id=%s error=%s", monitor.id, exc)

    from app.services.adaptive import note_check_outcome

    note_check_outcome(monitor, changed=True, succeeded=True)

    return None  # change detected – continue to next steps


# ---------------------------------------------------------------------------
# Step 3 – AI enrichment + ChangeEvent creation
# ---------------------------------------------------------------------------


def _create_change_event(
    db: Session,
    monitor: Monitor,
    run: MonitorRun,
    snapshot: Snapshot,
    ctx: _ChangeContext,
) -> ChangeEvent:
    """Run AI enrichment and persist the :class:`ChangeEvent` row."""
    workspace = db.get(Workspace, monitor.workspace_id)
    from app.services.usage import QuotaExceeded, assert_can_use_ai

    quota_ok = True
    if workspace is not None:
        try:
            assert_can_use_ai(db, workspace)
        except QuotaExceeded as exc:
            quota_ok = False
            logger.warning(
                "ai_quota_exceeded workspace_id=%s monitor_id=%s error=%s",
                workspace.id,
                monitor.id,
                exc,
            )
    # Over budget: keep the deterministic change detection and heuristic
    # summary, but never spend more server-managed tokens today.
    ai_enabled = (
        bool(workspace.ai_summaries_enabled) if workspace is not None else True
    ) and quota_ok
    watch_note = getattr(monitor, "watch_note", None)
    provider_config_valid = True
    try:
        llm_cfg = workspace_llm_config(workspace) if workspace is not None else None
    except ValueError as exc:
        logger.warning(
            "workspace_llm_config_invalid workspace_id=%s error=%s",
            monitor.workspace_id,
            exc,
        )
        llm_cfg = None
        provider_config_valid = False

    from app.config import get_settings as _get_settings

    _settings = _get_settings()
    effective_key = None
    if provider_config_valid:
        effective_key = (llm_cfg.get("api_key") if llm_cfg else None) or _settings.llm_api_key
    # P3: async path — heuristic placeholder now, LLM in background
    if (
        _settings.ai_async_enrichment
        and _settings.ai_summaries_enabled
        and effective_key
        and ai_enabled
    ):
        enrichment = enrich_change(
            workspace_id=monitor.workspace_id,
            monitor_name=monitor.name,
            url=monitor.url,
            mode=monitor.mode,
            deterministic_summary=ctx.summary,
            diff_text=ctx.diff_text,
            enabled=False,  # heuristic placeholder only; worker does the LLM call
            watch_note=watch_note,
            llm=None,
            brand=getattr(monitor, "brand", None),
            semantic_trigger=getattr(monitor, "semantic_trigger", None),
        )
        # Deterministic conditional suppression is final and must not be
        # deferred to (or overwritten by) an AI worker.
        conditional_reason = getattr(ctx, "suppressed_reason", None)
        if conditional_reason:
            enrichment.summary = format_conditional_summary(conditional_reason)
            enrichment.provider = "conditional"
            enrichment.is_noise = True
            enrichment.noise_reason = conditional_reason
        else:
            enrichment.provider = "heuristic_pending"
        ctx.enrichment = enrichment
        change = ChangeEvent(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            run_id=run.id,
            previous_snapshot_id=ctx.prev_snapshot_id,
            new_snapshot_id=snapshot.id,
            previous_hash=ctx.prev_hash,
            new_hash=run.content_hash,
            diff_summary=ctx.summary,
            ai_summary=enrichment.summary,
            ai_enrichment_pending=enrichment.provider == "heuristic_pending",
            change_category=enrichment.category,
            title=getattr(enrichment, "title", None),
            impact=getattr(enrichment, "impact", None),
            confidence=getattr(enrichment, "confidence", None),
            is_noise=bool(enrichment.is_noise),
            is_read=False,
        )
        db.add(change)
        db.flush()
        return change

    enrichment = enrich_change(
        workspace_id=monitor.workspace_id,
        monitor_name=monitor.name,
        url=monitor.url,
        mode=monitor.mode,
        deterministic_summary=ctx.summary,
        diff_text=ctx.diff_text,
        enabled=ai_enabled and provider_config_valid,
        watch_note=watch_note,
        llm=llm_cfg,
        brand=getattr(monitor, "brand", None),
        semantic_trigger=getattr(monitor, "semantic_trigger", None),
    )
    # P0: token accounting — record LLM usage for this change
    try:
        tokens = int(getattr(enrichment, "tokens_used", 0) or 0)
        if tokens:
            increment_ai_tokens(db, monitor.workspace_id, n=tokens)
    except Exception:  # noqa: BLE001
        logger.warning("ai_token_accounting_failed workspace_id=%s", monitor.workspace_id)
    ctx.enrichment = enrichment

    # Conditional suppression overrides AI triage — treat as noise with reason
    if getattr(ctx, "suppressed_reason", None):
        enrichment = AIEnrichment(
            summary=format_conditional_summary(ctx.suppressed_reason),
            category=getattr(enrichment, "category", None) or "other",
            provider=getattr(enrichment, "provider", "heuristic"),
            model=getattr(enrichment, "model", None),
            is_noise=True,
            noise_reason=ctx.suppressed_reason,
            tokens_used=getattr(enrichment, "tokens_used", 0),
            title=getattr(enrichment, "title", None),
            impact=getattr(enrichment, "impact", None),
            confidence=getattr(enrichment, "confidence", None),
        )
        ctx.enrichment = enrichment
        is_noise = True
        triage_reason = None
    else:
        # P0: single-call enrichment already includes triage (is_noise/noise_reason)
        # when a watch_note is present. Avoid a second LLM call.
        is_noise = bool(getattr(enrichment, "is_noise", False))
        triage_reason = getattr(enrichment, "noise_reason", None)
    # Single-call enrichment (LLM or SubQ) already carries the triage decision.
    # Do not call triage_change again here: with a SubQ gate that would spend a
    # second decision call and let it overwrite the first result.
    if is_noise:
        # Preserve category/model but surface triage reason for inbox visibility.
        # If LLM already supplied a noise_reason, show it; otherwise generic.
        display_reason = triage_reason or getattr(enrichment, "noise_reason", None)
        if display_reason and not enrichment.summary.startswith(TRIAGE_MARKER):
            # The reason goes on the first line, the model's own summary of
            # what changed follows below it — the reason alone used to
            # replace the summary, hiding the actual change. A SubQ noise
            # result is already formatted; applying it twice duplicated the
            # marker line in the stored summary.
            enrichment = apply_triage_reason(
                enrichment,
                display_reason,
                watch_note=watch_note,
            )
        ctx.enrichment = enrichment

    change = ChangeEvent(
        workspace_id=monitor.workspace_id,
        monitor_id=monitor.id,
        run_id=run.id,
        previous_snapshot_id=ctx.prev_snapshot_id,
        new_snapshot_id=snapshot.id,
        previous_hash=ctx.prev_hash,
        new_hash=run.content_hash,
        diff_summary=ctx.summary,
        ai_summary=enrichment.summary,
        change_category=enrichment.category,
        title=getattr(enrichment, "title", None),
        impact=getattr(enrichment, "impact", None),
        confidence=getattr(enrichment, "confidence", None),
        is_noise=is_noise,
        is_read=False,
    )
    db.add(change)
    db.flush()
    return change


# ---------------------------------------------------------------------------
# Step 4 – notification outbox + webhooks
# ---------------------------------------------------------------------------


def _queue_notifications(
    db: Session,
    monitor: Monitor,
    change: ChangeEvent,
    ctx: _ChangeContext,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Create ``NotificationOutbox`` entries and enqueue webhook deliveries.

    Returns ``(outbox_ids, webhook_ids)``.
    """
    enrichment = ctx.enrichment

    # AI-triaged noise is recorded as a ChangeEvent (visible under the Noise
    # filter) but must not generate notifications or outbound webhooks — this
    # is what makes triage actually quiet the noise.
    if change.is_noise:
        return [], []

    # Quota gate: fail closed *before* any NotificationOutbox row is created.
    # assert_can_use_notifications is added to usage.py by the same review-fix
    # batch, so import it lazily instead of binding it at module import time.
    from app.services.usage import (
        QuotaExceeded,
        assert_can_use_notifications,
        try_reserve_notification_slot,
    )

    workspace = db.get(Workspace, monitor.workspace_id)
    try:
        assert_can_use_notifications(db, workspace)
    except QuotaExceeded as exc:
        logger.warning(
            "notification_quota_exceeded monitor_id=%s change_id=%s error=%s "
            "— skipping outbox rows (fail closed)",
            monitor.id,
            change.id,
            exc,
        )
        return [], []

    # Cooldown / flapping guard (opt-in via alert_config): the change stays a
    # visible signal in the inbox, but outbound notify is skipped while the
    # quiet period holds or the monitor flaps between states.
    try:
        from app.services.conditional import check_rate_limits

        _allowed, _rate_reason = check_rate_limits(db, monitor, exclude_change_id=change.id)
        if not _allowed:
            logger.info(
                "notify_rate_limited monitor_id=%s change_id=%s reason=%s",
                monitor.id,
                change.id,
                _rate_reason,
            )
            return [], []
    except Exception as exc:  # noqa: BLE001
        logger.warning("rate_limit_eval_failed monitor_id=%s error=%s", monitor.id, exc)

    # webdog.ai parity: optional screenshot attached to every check/alert.
    # The object key is deterministic; the bytes are captured asynchronously
    # on the browser_checks queue AFTER commit (see capture_alert_screenshot),
    # so a slow Playwright launch never blocks check workers or delays
    # notifications. A failed/disabled capture simply leaves the key dangling.
    screenshot_path: str | None = None
    if monitor.screenshots_enabled:
        screenshot_path = f"screenshots/{monitor.id}/{change.run_id}.png"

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

    outbox_ids: list[uuid.UUID] = []
    for channel in channels:
        # ON CONFLICT DO NOTHING: the idempotency key makes a duplicate insert
        # a *normal* outcome rather than an error. A bare add()+flush() raised
        # IntegrityError whenever the same run reached this step twice (e.g. a
        # Dramatiq redelivery landing after a partial commit); that surfaced in
        # run_guard as an unhandled failure, which marked a healthy check as
        # failed and then re-raised so every retry failed identically — a poison
        # pill. Swallowing the conflict keeps the run green and the outbox
        # single-shot per (run, channel).
        stmt = (
            dialect_insert(NotificationOutbox)
            .values(
                id=uuid.uuid4(),
                workspace_id=monitor.workspace_id,
                change_event_id=change.id,
                channel_id=channel.id,
                payload={
                    "kind": "change",
                    "monitor_id": str(monitor.id),
                    "monitor_name": monitor.name,
                    "url": monitor.url,
                    "summary": ctx.summary,
                    "ai_summary": enrichment.summary if enrichment else None,
                    "title": getattr(enrichment, "title", None) if enrichment else None,
                    "impact": getattr(enrichment, "impact", None) if enrichment else None,
                    "category": enrichment.category if enrichment else None,
                    "diff": (ctx.diff_text or "")[:50_000],
                    "mode": monitor.mode,
                    "watch_note": getattr(monitor, "watch_note", None),
                    "screenshot_path": screenshot_path,
                    "change_event_id": str(change.id),
                    "channel_type": channel.type,
                    "to": channel.address,
                    "_quota_reserved": True,
                },
                status=OutboxStatus.PENDING.value,
                # Key on the run id (stable across Dramatiq retries of the same
                # run) rather than only change.id (freshly generated each
                # attempt), so a run that is ever processed twice cannot enqueue
                # duplicate notifications for the same change on the same
                # channel.
                idempotency_key=f"run:{change.run_id}:change:channel:{channel.id}",
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(NotificationOutbox.id)
        )
        try:
            with db.begin_nested():
                # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
                inserted_id = db.execute(stmt).scalar_one_or_none()
                if inserted_id is None:
                    logger.info(
                        "outbox_already_queued run_id=%s channel_id=%s",
                        change.run_id,
                        channel.id,
                    )
                    continue
                if not try_reserve_notification_slot(db, workspace or monitor.workspace_id):
                    raise QuotaExceeded("Daily notification quota exceeded")
        except QuotaExceeded as exc:
            logger.warning(
                "notification_quota_exceeded monitor_id=%s change_id=%s channel_id=%s error=%s",
                monitor.id,
                change.id,
                channel.id,
                exc,
            )
            break
        outbox_ids.append(inserted_id)

    # Outbound product webhooks (signed)
    from app.services.webhooks import enqueue_change_webhooks

    webhook_ids = enqueue_change_webhooks(
        db,
        workspace_id=monitor.workspace_id,
        event_type="change.detected",
        payload={
            "change_id": str(change.id),
            "monitor_id": str(monitor.id),
            "monitor_name": monitor.name,
            "url": monitor.url,
            "summary": ctx.summary,
            "ai_summary": enrichment.summary if enrichment else None,
            "title": getattr(enrichment, "title", None) if enrichment else None,
            "impact": getattr(enrichment, "impact", None) if enrichment else None,
            "category": enrichment.category if enrichment else None,
            "mode": monitor.mode,
            "screenshot_path": screenshot_path,
        },
        idempotency_base=f"change:{change.id}",
    )

    return outbox_ids, webhook_ids


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _live_run_status(db: Session, run: MonitorRun) -> str | None:
    """Re-read the run's status straight from the database.

    The reaper may mark a run FAILED while its worker is still fetching;
    without this fence the worker would commit SUCCEEDED over it afterwards
    ("resurrecting" a dead run) and double-count outcomes.

    The read deliberately goes through a *fresh* session: this transaction's
    own flushed-but-uncommitted writes are invisible to other sessions, and
    the fence must never treat this run's staged status as external news.

    The probe is bound to the **caller's** engine, not to the global
    ``app.db.SessionLocal``. ``SessionLocal`` is bound to the configured
    ``DATABASE_URL``, which is a different database than the one the caller
    is using whenever the caller runs against a test database - the probe
    would then query (or fail to connect to) the wrong Postgres entirely.
    """
    from sqlalchemy.orm import Session as _Session

    bind = db.get_bind()
    # A session bound directly to a Connection would reuse this transaction;
    # go through the Engine so the probe gets its own connection.
    engine = getattr(bind, "engine", bind)

    with _Session(bind=engine) as probe:
        return probe.scalar(select(MonitorRun.status).where(MonitorRun.id == run.id))


def _reaped_result(run: MonitorRun) -> PipelineResult:
    return PipelineResult(
        status=RunStatus.FAILED.value,
        error_code="run_reaped",
        error_message="Run was reaped or superseded before results could commit.",
    )


def _finish_early_run(db: Session, monitor: Monitor, run: MonitorRun) -> bool:
    """Commit a baseline/unchanged run through the same terminal fence.

    Adaptive counters are staged first so they commit atomically with the
    run; a lost fence rolls them back together with the snapshot.
    """
    from app.services.adaptive import note_check_outcome

    note_check_outcome(monitor, changed=False, succeeded=True)
    return _commit_terminal_success(db, run)


def _visual_region_change(
    prev_text: str,
    new_text: str,
    selector: str | None,
) -> tuple[str, str] | None:
    """Summary/diff for a clip region that appeared or disappeared, or *None*.

    A visual monitor whose clip selector stops matching records the
    ``REGION_MISSING_MARKER`` instead of failing every run. ``None`` means the
    two captures are the same (a still-missing region is not a new change), or
    neither is a marker, so the caller compares perceptual hashes as usual.
    """
    from app.services.visual import REGION_MISSING_MARKER

    region = selector or "(none)"
    prev_value = (prev_text or "").strip()
    new_value = (new_text or "").strip()
    if new_value == prev_value:
        # The marker is stable, so a region that is still missing settles
        # instead of alerting on every run.
        return None
    if new_value == REGION_MISSING_MARKER:
        return (
            "Visual change detected (watched region missing)",
            f"watched region selector: {region}\n"
            f"previous capture: {prev_value or '(none)'}\n"
            "new capture:      (region missing)\n",
        )
    if prev_value == REGION_MISSING_MARKER:
        return (
            "Visual change detected (watched region restored)",
            f"watched region selector: {region}\n"
            "previous capture: (region missing)\n"
            f"new capture:      {new_value}\n",
        )
    return None


def _visual_thresholds(monitor: Monitor, settings: object) -> tuple[int, int]:
    """Return (aHash threshold, pHash threshold) for a visual check.

    ``min_diff_chars`` is documented as the minimum perceptual distance for
    visual monitors, so when configured it *is* the threshold: a capture whose
    hamming distance is below it is "similar" (no change). This matches how
    ``should_alert`` applies the same value to suppression, and — unlike the
    other modes, where ``min_diff_chars`` is a minimum edit size to exceed — a
    larger value here means a *coarser* comparison, i.e. fewer alerts.

    Without a configured value the settings defaults apply. Previously a
    configured value was clamped with ``min(global, configured)``, which capped
    how coarse the comparison could get and inverted the documented semantics:
    raising ``min_diff_chars`` above the global default silently had no effect.
    """
    ahash = int(getattr(settings, "visual_ahash_threshold", 5))
    phash = int(getattr(settings, "visual_phash_threshold", 8))
    cfg = getattr(monitor, "alert_config", None) or {}
    try:
        need = int(cfg.get("min_diff_chars", 0))
    except (TypeError, ValueError):
        need = 0
    if need > 0:
        ahash = need
        phash = need
    return ahash, phash


def _commit_terminal_success(db: Session, run: MonitorRun) -> bool:
    """Fenced terminal SUCCEEDED commit for the current worker's run.

    The terminal write is a conditional UPDATE (``WHERE status = 'running'``),
    mirroring the claim fence in run_guard.py and the reaper's transitions:
    a reaper that wins the RUNNING -> FAILED transition inside the tiny window
    between the pre-commit fence read and this commit is no longer overwritten
    last-write-wins. Returns True when the fence fired (this worker still owns
    the run); False means the run's terminal state was set externally and the
    caller must roll back and report ``run_reaped``.
    """
    now = datetime.now(UTC)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    terminal = db.execute(
        sa_update(MonitorRun)
        .where(
            MonitorRun.id == run.id,
            MonitorRun.status == RunStatus.RUNNING.value,
        )
        .values(
            status=RunStatus.SUCCEEDED.value,
            finished_at=now,
            error_code=None,
            error_message=None,
        )
    )
    # rowcount exists on CursorResult; the Result stub omits it.
    if terminal.rowcount != 1:  # type: ignore[attr-defined]
        logger.warning(
            "terminal_write_fenced_off run_id=%s — run no longer RUNNING (reaped?); "
            "results rolled back",
            run.id,
        )
        # Roll back BEFORE returning: the fenced UPDATE autoflushed every
        # staged Snapshot/ChangeEvent/NotificationOutbox write. A commit here
        # would persist results for a run the reaper already marked FAILED.
        db.rollback()
        return False
    db.commit()
    # Keep the ORM object consistent with the committed row for the rest of
    # the request (PipelineResult reads run.status after commit expiry) without
    # reopening a transaction on the now-idle session.
    state = sa_inspect(run, raiseerr=False)
    if state is not None:
        run_dict = vars(run)
        run_dict["status"] = RunStatus.SUCCEEDED.value
        run_dict["finished_at"] = now
        run_dict["error_code"] = None
        run_dict["error_message"] = None
        state.expired_attributes.discard("status")
        state.expired_attributes.discard("finished_at")
        state.expired_attributes.discard("error_code")
        state.expired_attributes.discard("error_message")
    else:
        run.status = RunStatus.SUCCEEDED.value
        run.finished_at = now
        run.error_code = None
        run.error_message = None
    return True


def _enqueue_alert_screenshot(change_id: object, monitor_id: object, monitor_mode: str) -> None:
    """Hand a screenshot capture to the browser_checks queue (never raises).

    Visual monitors are skipped: their check already stored the exact capture
    that was hashed and compared under this run's object key, so a delayed
    recapture would overwrite it with a later page state and the Visual diff
    slider would then show a change that never triggered the alert.
    """
    if monitor_mode == "visual":
        logger.info("screenshot_enqueue_skipped mode=visual change_id=%s", change_id)
        return
    try:
        from app.workers.browser_checks import capture_alert_screenshot

        capture_alert_screenshot.send(str(change_id))
        logger.info("screenshot_enqueued change_id=%s monitor_id=%s", change_id, monitor_id)
    except Exception as exc:  # noqa: BLE001 - advisory; notifications already queued
        logger.warning("screenshot_enqueue_failed change_id=%s error=%s", change_id, exc)


def _store_visual_diff_overlay_by_ids(
    db: Session | None,
    *,
    monitor_id: uuid.UUID,
    run_id: uuid.UUID | None,
    prev_snapshot_id: uuid.UUID | None,
    prev_run_id: uuid.UUID | None,
    new_png: bytes,
    prev_raw_key: str | None = None,
) -> None:
    """Best-effort: generate and upload a highlighted pixel-diff PNG overlay."""
    if not new_png or run_id is None:
        return
    try:
        from app.services.visual import (
            MAX_SCREENSHOT_BYTES,
            build_visual_diff_png,
            encode_bounded_screenshot,
        )

        png_key = prev_raw_key
        if not png_key and prev_snapshot_id is not None and db is not None:
            prev_snap = db.get(Snapshot, prev_snapshot_id)
            if prev_snap is not None and prev_snap.raw_object_key:
                png_key = prev_snap.raw_object_key
        prev_png: bytes | None = get_bytes(png_key) if png_key else None
        if prev_png is None and prev_run_id is not None:
            prev_png = get_bytes(f"screenshots/{monitor_id}/{prev_run_id}.png")
        if not prev_png:
            return
        diff_png = build_visual_diff_png(prev_png, new_png)
        if not diff_png:
            return
        encoded = encode_bounded_screenshot(diff_png, max_bytes=MAX_SCREENSHOT_BYTES)
        if encoded is None:
            return
        diff_bytes, diff_ctype = encoded
        put_bytes(
            key=f"screenshots/{monitor_id}/{run_id}.diff.png",
            data=diff_bytes,
            content_type=diff_ctype,
        )
    except Exception as exc:  # noqa: BLE001 - pixel-diff overlay is advisory
        logger.debug("visual_diff_overlay_skipped run_id=%s error=%s", run_id, exc)


def _store_visual_diff_overlay(
    db: Session | None,
    monitor: Monitor,
    run: MonitorRun,
    ctx: _ChangeContext,
    new_png: bytes,
    *,
    prev_raw_key: str | None = None,
) -> None:
    if monitor.mode != "visual":
        return
    _store_visual_diff_overlay_by_ids(
        db,
        monitor_id=monitor.id,
        run_id=run.id,
        prev_snapshot_id=ctx.prev_snapshot_id,
        prev_run_id=getattr(ctx.prev_run, "id", None),
        new_png=new_png,
        prev_raw_key=prev_raw_key,
    )


def apply_fetch_result(
    db: Session,
    *,
    monitor: Monitor,
    run: MonitorRun,
    result: FetchResult,
    store_raw: bool = True,
) -> PipelineResult:
    """Persist run outcome from an already-fetched response. Commits the session."""
    # Reaper fence (entry): the run may have been reaped while fetching. If
    # it is no longer RUNNING, do not resurrect it — drop everything.
    live_status = _live_run_status(db, run)
    if live_status != RunStatus.RUNNING.value:
        logger.warning(
            "run_fenced run_id=%s status=%s — skipping commit (reaped?)",
            run.id,
            live_status,
        )
        db.rollback()
        return PipelineResult(
            status=live_status or RunStatus.FAILED.value,
            error_code="run_reaped",
            error_message="Run was reaped or superseded before results could commit.",
        )
    # Commit the check attempt independently so an in-pipeline failure
    # (HTTP >= 400, extraction error, empty extraction) whose fail_run() starts
    # with db.rollback() cannot wipe out the daily quota charge.
    increment_checks(db, monitor.workspace_id)
    db.commit()

    # Step 1 – extract & store snapshot
    snapshot, normalized, digest, items, error = _extract_and_store_snapshot(
        db,
        monitor,
        run,
        result,
        store_raw,
    )
    if error or snapshot is None:
        return error or PipelineResult(
            status=RunStatus.FAILED.value,
            error_code="internal_error",
            error_message="Snapshot missing after extraction",
        )

    # Step 2 – detect change vs. baseline / unchanged
    ctx = _ChangeContext()
    early = _detect_change(db, monitor, run, snapshot, normalized, digest, result, items, ctx)
    if early:
        return early

    # Step 3 – AI enrichment & ChangeEvent
    change = _create_change_event(db, monitor, run, snapshot, ctx)

    # Step 4 – notification outbox & webhooks (deferred when async enrichment pending)
    enrichment = getattr(ctx, "enrichment", None)
    if enrichment is not None and getattr(enrichment, "provider", None) == "heuristic_pending":
        change_id = change.id
        diff_text = ctx.diff_text
        # Read the flag BEFORE the commit: commit() expires the ORM objects,
        # so touching monitor.screenshots_enabled afterwards would lazy-load
        # it and re-open a transaction - and the AI actor must be enqueued
        # with the session idle and the change already durable.
        screenshots_enabled = monitor.screenshots_enabled
        monitor_mode = monitor.mode
        monitor_id = monitor.id
        run_id = run.id
        prev_snapshot_id = ctx.prev_snapshot_id
        prev_run_id = getattr(ctx.prev_run, "id", None)
        prev_raw_key: str | None = None
        if monitor_mode == "visual" and prev_snapshot_id is not None:
            prev_snap = db.get(Snapshot, prev_snapshot_id)
            prev_raw_key = getattr(prev_snap, "raw_object_key", None)
        # Fenced terminal write: only lands while the run is still RUNNING.
        if not _commit_terminal_success(db, run):
            db.rollback()
            return PipelineResult(
                status=RunStatus.FAILED.value,
                error_code="run_reaped",
                error_message="Run was reaped or superseded before results could commit.",
            )
        if screenshots_enabled:
            _enqueue_alert_screenshot(change_id, monitor_id, monitor_mode)
        from app.workers.ai_enrich import enrich_change_event

        try:
            enrich_change_event.send(str(change_id), diff_text)
            logger.info("ai_enrich_enqueued change_id=%s monitor_id=%s", change_id, monitor_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ai_enrich_enqueue_failed change_id=%s error=%s", change_id, exc)
            # The placeholder is already committed. A broker outage must not
            # strand the change with a heuristic summary and no notification:
            # fall back to running the enrichment inline in this worker.
            try:
                enrich_change_event(str(change_id), diff_text)
                logger.info("ai_enrich_inline_fallback_done change_id=%s", change_id)
            except Exception:  # noqa: BLE001
                logger.exception("ai_enrich_inline_fallback_failed change_id=%s", change_id)
                try:
                    from app.workers.ai_enrich import recover_exhausted_enrichment

                    # Direct execution bypasses Dramatiq's exhaustion callback.
                    recover_exhausted_enrichment.fn(
                        {"args": [str(change_id), diff_text], "kwargs": {}},
                        {"retries": 0},
                    )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "ai_enrich_inline_notification_fallback_failed change_id=%s", change_id
                    )
        if monitor_mode == "visual":
            # Generate pixel-diff overlay after notifications/enrichment are
            # dispatched, without re-opening a DB transaction on the idle session.
            _store_visual_diff_overlay_by_ids(
                None,
                monitor_id=monitor_id,
                run_id=run_id,
                prev_snapshot_id=prev_snapshot_id,
                prev_run_id=prev_run_id,
                new_png=result.content,
                prev_raw_key=prev_raw_key,
            )
        return PipelineResult(
            status=run.status,
            content_hash=digest,
            change_event_id=change_id,
            outbox_ids=[],
        )
    outbox_ids, webhook_ids = _queue_notifications(db, monitor, change, ctx)

    # Read pre-commit values before commit expires ORM attributes.
    monitor_mode_sync = monitor.mode
    monitor_id_sync = monitor.id
    screenshots_enabled_sync = monitor.screenshots_enabled
    change_id_sync = change.id
    run_id_sync = run.id
    prev_snapshot_id_sync = ctx.prev_snapshot_id
    prev_run_id_sync = getattr(ctx.prev_run, "id", None)
    prev_raw_key_sync: str | None = None
    if monitor_mode_sync == "visual" and prev_snapshot_id_sync is not None:
        prev_snap_sync = db.get(Snapshot, prev_snapshot_id_sync)
        prev_raw_key_sync = getattr(prev_snap_sync, "raw_object_key", None)

    # Reaper fence (pre-commit): re-read status in-transaction; a run reaped
    # during the pipeline must not be resurrected — roll back the snapshot,
    # change event and outbox rows instead of committing them.
    live_status = _live_run_status(db, run)
    if live_status != RunStatus.RUNNING.value:
        logger.warning(
            "run_fenced run_id=%s status=%s — rolling back results (reaped?)",
            run.id,
            live_status,
        )
        db.rollback()
        return PipelineResult(
            status=live_status or RunStatus.FAILED.value,
            error_code="run_reaped",
            error_message="Run was reaped or superseded before results could commit.",
        )
    # Fence passed: this is the one true terminal commit for the run — a
    # fenced conditional UPDATE so a reaper that wins the transition inside
    # the read-to-commit window cannot be overwritten last-write-wins.
    if not _commit_terminal_success(db, run):
        db.rollback()
        return PipelineResult(
            status=_live_run_status(db, run) or RunStatus.FAILED.value,
            error_code="run_reaped",
            error_message="Run was reaped or superseded before results could commit.",
        )

    if screenshots_enabled_sync:
        _enqueue_alert_screenshot(change_id_sync, monitor_id_sync, monitor_mode_sync)

    # enqueue webhook deliveries after commit
    if webhook_ids:
        try:
            from app.workers.webhooks import deliver_webhook_message

            for wid in webhook_ids:
                deliver_webhook_message.send(str(wid))
        except Exception:  # noqa: BLE001
            logger.exception("webhook_enqueue_failed")

    if monitor_mode_sync == "visual":
        _store_visual_diff_overlay_by_ids(
            None,
            monitor_id=monitor_id_sync,
            run_id=run_id_sync,
            prev_snapshot_id=prev_snapshot_id_sync,
            prev_run_id=prev_run_id_sync,
            new_png=result.content,
            prev_raw_key=prev_raw_key_sync,
        )

    return PipelineResult(
        status=run.status,
        content_hash=digest,
        change_event_id=change_id_sync,
        outbox_ids=outbox_ids,
    )
