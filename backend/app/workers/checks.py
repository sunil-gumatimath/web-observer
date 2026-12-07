"""HTTP check worker."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

import dramatiq

from app.config import get_settings
from app.models import Monitor
from app.models.entities import RunStatus, needs_browser
from app.services import context_dev
from app.services.fetcher import FetchError, FetchResult, fetch_url
from app.services.sitemap import SitemapError, sitemap_monitor_text
from app.workers.broker import redis_broker  # noqa: F401
from app.workers.run_guard import execute_monitored_run

logger = logging.getLogger(__name__)
settings = get_settings()

MODE_SITE_LINKS = "site_links"
MODE_README = "readme"
MODE_SECURITY_SCAN = "security_scan"

# Only retry through the paid provider when the local fetch was plausibly
# blocked or timed out. A 404 is a real result, never a reason to spend credits.
_PROVIDER_FAILOVER_CODES = frozenset({"bot_challenge", "http_error", "read_timeout"})
_PROVIDER_HTTP_STATUSES = frozenset({401, 403, 429})


def _try_provider_fallback(
    url: str, *, timeout_seconds: int, max_response_bytes: int
) -> FetchResult | None:
    """Attempt Context.dev markdown scrape; return None on provider error."""
    started = time.perf_counter()
    try:
        markdown = context_dev.scrape_markdown(url, timeout_seconds=timeout_seconds)
    except Exception as provider_exc:  # noqa: BLE001 - never mask the original
        logger.warning("page_provider_fallback_failed url=%s error=%s", url, provider_exc)
        return None
    encoded = markdown.encode("utf-8")
    if len(encoded) > max_response_bytes:
        raise FetchError(
            "response_too_large",
            f"Provider response size exceeds limit {max_response_bytes}",
        )
    logger.info("page_provider_fallback_used url=%s chars=%s", url, len(markdown))
    return FetchResult(
        final_url=url,
        status_code=200,
        content=encoded,
        text=markdown,
        content_type="text/markdown; charset=utf-8",
        latency_ms=round((time.perf_counter() - started) * 1000),
        provider_markdown=markdown,
    )


def fetch_page_with_provider_fallback(
    url: str,
    *,
    monitor_mode: str,
    timeout_seconds: int,
    max_response_bytes: int,
    respect_robots: bool = True,
    primary=None,
    primary_kwargs: dict | None = None,
    allow_provider_fallback: bool = True,
) -> FetchResult:
    """Fetch a page locally; retry via Context.dev only when it looks blocked."""
    fetch = primary or fetch_url
    kwargs: dict = {
        "timeout_seconds": timeout_seconds,
        "max_response_bytes": max_response_bytes,
    }
    # Only fetch_url accepts the mode hint; injected primaries (notably the
    # browser fetcher) have their own signature and must not receive it.
    if primary is None:
        kwargs["mode"] = monitor_mode
    if respect_robots:
        kwargs["respect_robots"] = True
    if primary_kwargs:
        kwargs.update(primary_kwargs)
    pk = primary_kwargs or {}
    # Provider fallback sends an unauthenticated GET without waiting for a SPA
    # selector; skip it whenever the monitor configures custom request semantics.
    disallows_provider = (
        not allow_provider_fallback
        or str(pk.get("http_method") or "GET").strip().upper() != "GET"
        or pk.get("request_body") is not None
        or bool(pk.get("request_headers"))
        or bool(str(pk.get("wait_selector") or "").strip())
    )
    try:
        result = fetch(url, **kwargs)
    except FetchError as exc:
        if disallows_provider or monitor_mode != "page_content" or not context_dev.is_configured():
            raise
        if exc.code not in _PROVIDER_FAILOVER_CODES:
            raise
        if exc.code == "http_error" and exc.http_status not in _PROVIDER_HTTP_STATUSES:
            raise
        fallback = _try_provider_fallback(
            url, timeout_seconds=timeout_seconds, max_response_bytes=max_response_bytes
        )
        if fallback is None:
            raise
        return fallback

    if (
        not disallows_provider
        and monitor_mode == "page_content"
        and result.status_code in _PROVIDER_HTTP_STATUSES
        and context_dev.is_configured()
    ):
        fallback = _try_provider_fallback(
            url, timeout_seconds=timeout_seconds, max_response_bytes=max_response_bytes
        )
        if fallback is not None:
            return fallback
    return result


def fetch_product_price_with_provider(monitor: Monitor, *, fallback_fetch) -> FetchResult:
    """Fetch unscoped product_price via Context.dev directly, skipping page download."""
    from app.services.pipeline import monitor_uses_custom_request

    has_price_scope = bool((monitor.css_selector or "").strip()) or bool(monitor.ignore_selectors)
    track_stock = bool((getattr(monitor, "alert_config", None) or {}).get("track_stock"))
    uses_custom_request = monitor_uses_custom_request(monitor)
    if (
        context_dev.is_configured()
        and not has_price_scope
        and not track_stock
        and not uses_custom_request
    ):
        started = time.perf_counter()
        try:
            price = context_dev.scrape_product_price(
                monitor.url,
                timeout_seconds=monitor.timeout_seconds,
            )
            encoded = price.encode("utf-8")
            return FetchResult(
                final_url=monitor.url,
                status_code=200,
                content=encoded,
                text=price,
                content_type="text/plain; charset=utf-8; provider=context_dev",
                latency_ms=round((time.perf_counter() - started) * 1000),
            )
        except Exception as exc:  # noqa: BLE001 - provider is best-effort
            logger.warning(
                "product_price_provider_failed monitor_id=%s error=%s; fetching page locally",
                monitor.id,
                exc,
            )
    return fallback_fetch()


@dramatiq.actor(queue_name="http_checks", max_retries=3, time_limit=120_000)
def run_http_check(run_id: str) -> None:
    """Execute a single HTTP monitor run end-to-end."""

    def _pre_run_hook(monitor, run, db):
        # Misrouted browser job. The queue is derived from the mode (see
        # needs_browser), so this fires only for a monitor that genuinely needs
        # Playwright: site_links/rss_feed/readme/security_scan/html_meta stay
        # on THIS worker even when a stale js_required says otherwise.
        if needs_browser(monitor):
            from app.workers.browser_checks import run_browser_check

            run.status = RunStatus.QUEUED.value
            # Restart the reaper's QUEUED clock so HTTP queue backlog does not
            # eat into the browser queue's grace window.
            run.queued_at = datetime.now(UTC)
            db.commit()
            run_browser_check.send(run_id)
            return True
        return False

    def _fetch(monitor: Monitor, db) -> FetchResult:
        if monitor.mode == MODE_SITE_LINKS:
            started = time.perf_counter()
            try:
                text = sitemap_monitor_text(
                    monitor.url,
                    timeout_seconds=monitor.timeout_seconds,
                    max_response_bytes=monitor.max_response_bytes,
                )
            except SitemapError as exc:
                # A sitemap that exists but lists no pages is a readable
                # result: report it as an emptied inventory so the pipeline
                # records "all URLs removed" instead of failing every run.
                # Only once a baseline exists — otherwise there is nothing to
                # have removed, and the run keeps the sitemap_error failure.
                if exc.code != "sitemap_empty":
                    raise FetchError("sitemap_error", str(exc)) from exc
                from app.services.pipeline import has_previous_success

                if not has_previous_success(db, monitor):
                    raise FetchError("sitemap_error", str(exc)) from exc
                text = ""
            content = text.encode("utf-8")
            if len(content) > monitor.max_response_bytes:
                raise FetchError(
                    "response_too_large",
                    f"Sitemap URL list size {len(content)} exceeds limit "
                    f"{monitor.max_response_bytes}",
                )
            return FetchResult(
                final_url=monitor.url,
                status_code=200,
                content=content,
                text=text,
                content_type="text/plain; charset=utf-8",
                # round() returns an int here and avoids a lint-rule trip on
                # unchecked int() conversion of a value that cannot fail.
                latency_ms=round((time.perf_counter() - started) * 1000),
            )
        if monitor.mode == MODE_README:
            started = time.perf_counter()
            from app.services.readme import fetch_readme_text

            try:
                text, final_url = fetch_readme_text(
                    monitor.url,
                    timeout_seconds=monitor.timeout_seconds,
                    max_response_bytes=monitor.max_response_bytes,
                )
            except Exception as exc:  # noqa: BLE001
                # Preserve ExtractionError code when possible
                code = getattr(exc, "code", "readme_not_found")
                raise FetchError(code, str(exc)) from exc
            content = text.encode("utf-8")
            if len(content) > monitor.max_response_bytes:
                raise FetchError(
                    "response_too_large",
                    f"README size {len(content)} exceeds limit {monitor.max_response_bytes}",
                )
            return FetchResult(
                final_url=final_url,
                status_code=200,
                content=content,
                text=text,
                content_type="text/markdown; charset=utf-8",
                latency_ms=round((time.perf_counter() - started) * 1000),
            )
        if monitor.mode == MODE_SECURITY_SCAN:
            started = time.perf_counter()
            from app.services.security_scan import scan_url

            try:
                return scan_url(
                    monitor.url,
                    timeout_seconds=monitor.timeout_seconds,
                    max_response_bytes=monitor.max_response_bytes,
                )
            except FetchError:  # noqa: TRY203 - re-raise unchanged, latency fresh
                started_delta = time.perf_counter() - started
                logger.debug("security_scan_fetch_failed latency=%.2fs", started_delta)
                raise
        req_kwargs: dict[str, object] = {}
        method = (getattr(monitor, "http_method", "GET") or "GET").strip().upper()
        if method != "GET":
            req_kwargs["http_method"] = method
        req_body = getattr(monitor, "request_body", None)
        if req_body is not None and method == "POST":
            req_kwargs["request_body"] = req_body
        get_hdrs = getattr(monitor, "get_request_headers", None)
        custom_hdrs = get_hdrs() if callable(get_hdrs) else None
        if custom_hdrs:
            req_kwargs["request_headers"] = custom_hdrs

        if monitor.mode == "page_content":
            is_scoped_page = bool((monitor.css_selector or "").strip()) or bool(
                monitor.ignore_selectors
            )
            return fetch_page_with_provider_fallback(
                monitor.url,
                monitor_mode=monitor.mode,
                timeout_seconds=monitor.timeout_seconds,
                max_response_bytes=monitor.max_response_bytes,
                primary_kwargs=req_kwargs or None,
                allow_provider_fallback=not is_scoped_page,
            )
        if monitor.mode == "product_price":
            return fetch_product_price_with_provider(
                monitor,
                fallback_fetch=lambda: fetch_url(
                    monitor.url,
                    timeout_seconds=monitor.timeout_seconds,
                    max_response_bytes=monitor.max_response_bytes,
                    respect_robots=True,
                    mode=monitor.mode,
                    **req_kwargs,  # type: ignore[arg-type]
                ),
            )
        return fetch_url(
            monitor.url,
            timeout_seconds=monitor.timeout_seconds,
            max_response_bytes=monitor.max_response_bytes,
            respect_robots=True,
            mode=monitor.mode,
            **req_kwargs,  # type: ignore[arg-type]
        )

    execute_monitored_run(
        run_id,
        _fetch,
        pre_run_hook=_pre_run_hook,
        worker_label="check",
    )
