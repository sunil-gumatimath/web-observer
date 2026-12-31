from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete as sa_delete
from sqlalchemy import select, true
from sqlalchemy import update as sa_update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased

from app.auth import (
    ROLE_RANK,
    AuthPrincipal,
    get_current_principal,
    require_role,
    require_workspace_member,
)
from app.db import get_db
from app.models import (
    ChangeEvent,
    Monitor,
    MonitorConfigVersion,
    MonitorRun,
    NotificationChannel,
    Snapshot,
    Workspace,
)
from app.models.entities import (
    PLAIN_HTTP_MODES,
    RunStatus,
)
from app.models.entities import needs_browser as monitor_needs_browser
from app.rate_limit import limiter
from app.schemas import (
    BrandInfoOut,
    BrandInfoRequest,
    LatestChangeOut,
    ManualRunOut,
    MonitorCreate,
    MonitorOut,
    MonitorUpdate,
    _MonitorRuleMixin,
    normalize_tags,
    validate_http_request_policy,
    validate_json_wildcard_numeric_rules,
)
from app.security.ssrf import SSRFError, validate_url_for_fetch
from app.services.audit import write_audit
from app.services.branding import (
    brand_asset_keys,
    delete_superseded_brand_assets,
    fetch_brand_info,
    store_brand_assets,
)
from app.services.bulk_import import import_monitors
from app.services.fetcher import _origin
from app.services.selector_preview import PreviewError, fetch_selector_preview
from app.services.sitemap import SitemapError, discover_sitemap_urls, name_from_url
from app.services.storage import (
    StorageError,
    delete_object,
    delete_objects,
)
from app.services.usage import (
    QuotaExceeded,
    assert_can_run_check,
    try_reserve_check_slot,
)
from app.workers.branding import capture_brand_preview as enqueue_brand_preview
from app.workers.branding import enqueue_brand_enrichment_for
from app.workers.branding import enrich_monitor_brand as enqueue_brand_enrichment
from app.workers.enqueue import enqueue_check

Principal = Annotated[AuthPrincipal, Depends(get_current_principal)]
Db = Annotated[Session, Depends(get_db)]
MemberWs = Annotated[Workspace, Depends(require_role("member"))]
AnyWs = Annotated[Workspace, Depends(require_workspace_member)]

router = APIRouter(prefix="/api/v1", tags=["monitors"])

logger = logging.getLogger(__name__)


def _get_monitor(db: Session, workspace_id: UUID, monitor_id: UUID) -> Monitor:
    monitor = db.scalar(
        select(Monitor).where(Monitor.id == monitor_id, Monitor.workspace_id == workspace_id)
    )
    if monitor is None:
        raise HTTPException(status_code=404, detail="Monitor not found")
    return monitor


def _validate_url_or_400(url: str, *, resolve_dns: bool = False) -> None:
    try:
        validate_url_for_fetch(url, resolve_dns=resolve_dns)
    except SSRFError as exc:
        raise HTTPException(
            status_code=400, detail={"error_code": exc.code, "message": str(exc)}
        ) from exc


def _normalize_readme_url_or_400(url: str, *, message_suffix: str = "") -> str:
    try:
        from app.services.readme import normalize_readme_url

        return normalize_readme_url(url)
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "invalid_url")
        raise HTTPException(
            status_code=400,
            detail={"error_code": code, "message": f"{exc}{message_suffix}"},
        ) from exc


def _enforce_plan_min_interval(workspace: Workspace, interval: int | None) -> None:
    from app.services.plans import get_plan

    plan = get_plan(workspace)
    if (interval or 0) < plan.min_interval_minutes:
        raise HTTPException(
            status_code=400,
            detail=f"Minimum interval for plan {plan.name} is {plan.min_interval_minutes} minutes",
        )


@router.get(
    "/workspaces/{workspace_id}/monitors",
    response_model=list[MonitorOut],
)
def list_monitors(
    workspace_id: UUID,
    db: Db,
    _workspace: AnyWs,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
) -> list[Monitor]:
    # Latest change per monitor via a LATERAL join: the subquery runs once per
    # monitor, walks ix_change_events_monitor_created and stops at the first
    # row, so cost scales with the number of monitors (plan-capped) rather than
    # with how much change history the workspace has accumulated.
    #
    # The previous DISTINCT ON form was correct but unbounded — it read and
    # sorted *every* change event in the workspace on every dashboard load, so
    # a long-lived workspace paid for its entire history on every request.
    latest_change = (
        select(ChangeEvent)
        .where(ChangeEvent.monitor_id == Monitor.id)
        .order_by(ChangeEvent.created_at.desc())
        .limit(1)
        .lateral("latest_change")
    )
    latest_ce = aliased(ChangeEvent, latest_change)

    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    rows = db.execute(
        select(Monitor, latest_ce)
        .select_from(Monitor)
        .outerjoin(latest_ce, true())
        .where(Monitor.workspace_id == workspace_id)
        .order_by(Monitor.created_at.desc())
        .offset(skip)
        .limit(limit)
    ).all()

    monitors: list[Monitor] = []
    for monitor_row, ce in rows:
        # Monitor has no latest_change column; the ORM instance just carries
        # it for the response serializer (MonitorOut.latest_change).
        monitor_row.latest_change = (  # type: ignore[attr-defined]
            LatestChangeOut.model_validate(ce) if ce is not None else None
        )
        monitors.append(monitor_row)
    return monitors


@router.get(
    "/workspaces/{workspace_id}/monitors/{monitor_id}",
    response_model=MonitorOut,
)
def get_monitor(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: AnyWs,
) -> Monitor:
    return _get_monitor(db, workspace_id, monitor_id)


@router.post(
    "/workspaces/{workspace_id}/monitors",
    response_model=MonitorOut,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("20/minute")
def create_monitor(
    request: Request,
    workspace_id: UUID,
    body: MonitorCreate,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> Monitor:
    if (
        body.notification_email
        and ROLE_RANK.get(principal.role_hint or "viewer", 0) < ROLE_RANK["admin"]
    ):
        raise HTTPException(status_code=403, detail="Admin role required for email notifications")
    workspace = db.get(Workspace, workspace_id)
    assert workspace is not None
    from app.services.plans import assert_can_create_monitor

    try:
        assert_can_create_monitor(db, workspace)
    except QuotaExceeded as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _enforce_plan_min_interval(workspace, body.schedule_interval_minutes)

    if body.mode == "readme":
        readme_url = _normalize_readme_url_or_400(body.url)
    else:
        readme_url = body.url
        # Worker re-validates with resolve_dns=True before any outbound fetch.
        _validate_url_or_400(body.url, resolve_dns=False)
    now = datetime.now(UTC)
    # Browser rendering is only used when explicitly requested (js_required).
    js_required = body.js_required
    monitor = Monitor(
        workspace_id=workspace_id,
        name=body.name,
        url=readme_url,
        mode=body.mode,
        css_selector=body.css_selector,
        wait_selector=body.wait_selector,
        schedule_interval_minutes=body.schedule_interval_minutes,
        timezone=body.timezone,
        next_run_at=now,
        enabled=True,
        config_version=1,
        timeout_seconds=body.timeout_seconds,
        max_response_bytes=body.max_response_bytes,
        js_required=js_required,
        watch_note=(body.watch_note or None),
        semantic_trigger=(body.semantic_trigger or None),
        ignore_selectors=body.ignore_selectors,
        ignore_regexes=body.ignore_regexes,
        alert_config=body.alert_config,
        tags=normalize_tags(body.tags),
        screenshots_enabled=body.screenshots_enabled,
        http_method=body.http_method,
        request_body=body.request_body if body.http_method == "POST" else None,
        base_interval_minutes=body.schedule_interval_minutes,
    )
    monitor.set_request_headers(body.request_headers)
    db.add(monitor)
    db.flush()
    db.add(
        MonitorConfigVersion(
            monitor_id=monitor.id,
            version=1,
            url=monitor.url,
            mode=monitor.mode,
            css_selector=monitor.css_selector,
        )
    )

    if body.notification_email:
        existing = db.scalar(
            select(NotificationChannel).where(
                NotificationChannel.workspace_id == workspace_id,
                NotificationChannel.address == str(body.notification_email),
            )
        )
        if existing is None:
            db.add(
                NotificationChannel(
                    workspace_id=workspace_id,
                    type="email",
                    address=str(body.notification_email),
                    enabled=True,
                )
            )

    immediate_run: MonitorRun | None = None
    if body.run_now:
        if not try_reserve_check_slot(db, workspace_id):
            logger.info(
                "create_run_now_skipped_quota workspace_id=%s monitor_id=%s",
                workspace_id,
                monitor.id,
            )
        else:
            immediate_run = MonitorRun(
                monitor_id=monitor.id,
                workspace_id=workspace_id,
                config_version=monitor.config_version,
                idempotency_key=f"create:{monitor.id}:{uuid4().hex}",
                scheduled_at=now,
                queued_at=now,
                status=RunStatus.QUEUED.value,
                attempt=1,
                quota_reserved=True,
            )
            db.add(immediate_run)
            # Advance next_run_at and commit MonitorRun in the same transaction
            # so the scheduler cannot claim a duplicate initial run in flight.
            monitor.next_run_at = now + timedelta(minutes=monitor.schedule_interval_minutes)

    db.flush()
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitor.created",
        resource_type="monitor",
        resource_id=str(monitor.id),
        meta={"name": monitor.name, "url": monitor.url},
    )
    db.commit()
    db.refresh(monitor)

    # Brand-aware dashboard: best-effort auto-populate logo/title/description/hero
    # from the page's HTML meta (og:title, og:description, og:image, favicon).
    # Dispatched to a background worker rather than fetched inline: it is an
    # outbound request to a user-supplied URL, and doing it here stalled an API
    # worker thread for the whole fetch on a path where the caller never sees
    # the brand data before the response returns.
    try:
        # Imported under an alias: this module also defines a route handler
        # named `enrich_monitor_brand`.
        enqueue_brand_enrichment.send(str(monitor.id), False)
    except Exception as exc:  # noqa: BLE001 - brand is optional enrichment
        logger.warning("brand_enrich_enqueue_failed monitor_id=%s error=%s", monitor.id, exc)

    # Optionally enqueue the first check in the same request so the frontend
    # doesn't need a second round-trip (saves ~0.7s Neon + HTTP). Fail-open:
    # if Redis publish fails, the queued MonitorRun is recovered by the reaper.
    if immediate_run is not None:
        try:
            enqueue_check(
                str(immediate_run.id),
                needs_browser=monitor_needs_browser(monitor),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("create_auto_run_enqueue_failed monitor_id=%s error=%s", monitor.id, exc)

    return monitor


class SitemapDiscoverIn(BaseModel):
    url: str = Field(max_length=2048)
    max_urls: int = Field(default=200, ge=1, le=200)


class SitemapCreateIn(_MonitorRuleMixin, BaseModel):
    url: str = Field(max_length=2048)
    # Bounded: each URL becomes a monitor row, so one request cannot create an
    # unbounded batch (individual monitors still count against plan quotas).
    urls: list[str] = Field(min_length=1, max_length=200)
    mode: str = "page_content"
    css_selector: str | None = Field(default=None, max_length=300)
    schedule_interval_minutes: int = Field(default=60, ge=1, le=525_600)
    js_required: bool = False
    ignore_selectors: list[str] | None = None
    ignore_regexes: list[str] | None = None

    @field_validator("urls")
    @classmethod
    def _cap_url_length(cls, v: list[str]) -> list[str]:
        for u in v:
            if len(u) > 2048:
                raise ValueError("individual URLs are capped at 2048 characters")
        return v


@router.post("/workspaces/{workspace_id}/monitors/discover-sitemap")
@limiter.limit("10/minute")
def discover_sitemap(
    request: Request,
    workspace_id: UUID,
    body: SitemapDiscoverIn,
    db: Db,
    _workspace: MemberWs,
) -> dict:
    """Locate and parse a site's sitemap, returning the discovered page URLs.

    Read-only: does not create monitors. The client presents these for the
    user to select before calling ``from-sitemap``.
    """
    _validate_url_or_400(body.url, resolve_dns=True)
    try:
        urls = discover_sitemap_urls(
            body.url,
            max_urls=body.max_urls,
            timeout_seconds=8,
            total_timeout_seconds=20.0,
        )
    except SitemapError as exc:
        raise HTTPException(
            status_code=422, detail={"error_code": exc.code, "message": exc.message}
        ) from exc
    return {"url": body.url, "urls": urls, "count": len(urls)}


@router.post("/workspaces/{workspace_id}/monitors/from-sitemap")
@limiter.limit("10/minute")
def create_from_sitemap(
    request: Request,
    workspace_id: UUID,
    body: SitemapCreateIn,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> dict:
    """Create monitors for a selected subset of sitemap-discovered URLs.

    Reuses the bulk-import pipeline so dedupe, plan/quota limits, SSRF
    validation, and scheduler enrollment all behave identically to CSV/JSON
    import.
    """
    _validate_url_or_400(body.url, resolve_dns=True)

    rows = [
        {
            "name": name_from_url(u),
            "url": u,
            "mode": body.mode,
            "css_selector": body.css_selector,
            "schedule_interval_minutes": body.schedule_interval_minutes,
            "js_required": body.js_required,
            "ignore_selectors": body.ignore_selectors,
            "ignore_regexes": body.ignore_regexes,
        }
        for u in body.urls
    ]

    result = import_monitors(db, _workspace, rows)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitors.import_sitemap",
        resource_type="monitor",
        meta={
            "created": len(result.created),
            "skipped": len(result.skipped),
            "errors": len(result.errors),
        },
    )
    db.commit()
    # No per-row Chromium capture for bulk creates; the monitor page captures
    # a screenshot on demand when a site has no usable brand image.
    enqueue_brand_enrichment_for(result.created, capture_preview=False)
    return {
        "created": result.created,
        "skipped": result.skipped,
        "errors": result.errors,
        "created_count": len(result.created),
    }


@router.post(
    "/workspaces/{workspace_id}/monitors/brand-info",
    response_model=BrandInfoOut,
)
@limiter.limit("30/minute")
def monitor_brand_info(
    request: Request,
    workspace_id: UUID,
    body: BrandInfoRequest,
    db: Db,
    _workspace: MemberWs,
) -> BrandInfoOut:
    """Preview brand metadata for a URL without creating a monitor.

    Authentication required (brand lookup is only a convenience); the result is
    plaintext meta + remote image URLs that the client can show before saving.
    """
    _validate_url_or_400(body.url, resolve_dns=True)
    meta = fetch_brand_info(body.url)
    return BrandInfoOut(
        title=meta.title,
        description=meta.description,
        logo_url=next(iter(meta.logo_candidates), None),
        hero_url=next(iter(meta.hero_candidates), None),
        logo_candidates=list(meta.logo_candidates),
        hero_candidates=list(meta.hero_candidates),
        assets_available=True,
    )


class SelectorPreviewIn(BaseModel):
    url: str = Field(max_length=2048)
    js_required: bool = False


class SelectorPreviewOut(BaseModel):
    final_url: str
    html: str
    truncated: bool


@router.post(
    "/workspaces/{workspace_id}/monitors/selector-preview",
    response_model=SelectorPreviewOut,
)
# Rate-limited: each call is an outbound fetch to a user-supplied URL.
@limiter.limit("10/minute")
def selector_preview(
    request: Request,
    workspace_id: UUID,
    body: SelectorPreviewIn,
    db: Db,
    _workspace: MemberWs,
) -> SelectorPreviewOut:
    """Fetch a URL server-side and return sanitized HTML for element picking.

    The frontend cannot fetch arbitrary targets directly (CORS), so the
    backend proxies: same SSRF-pinned fetcher as checks, scripts/frames and
    event handlers stripped, ``<base href>`` injected. The client renders
    the HTML inertly (no script execution, clicks intercepted) and lets the
    user click an element to synthesize a resilient CSS selector.
    """
    _validate_url_or_400(body.url, resolve_dns=True)
    try:
        preview = fetch_selector_preview(body.url, js_required=body.js_required)
    except PreviewError as exc:
        http_status = 429 if exc.code == "preview_busy" else 400
        raise HTTPException(
            status_code=http_status,
            detail={"error_code": exc.code, "message": str(exc)},
        ) from exc
    return SelectorPreviewOut(
        final_url=preview.final_url, html=preview.html, truncated=preview.truncated
    )


@router.post(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/brand",
    response_model=MonitorOut,
)
# Rate-limited because this one still runs inline: it is an explicit
# user-initiated refresh where the caller is waiting on the result, so it stays
# synchronous — but each call is an outbound fetch to a user-supplied URL and
# blocks a worker thread until it resolves.
@limiter.limit("10/minute")
def enrich_monitor_brand(
    request: Request,
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: MemberWs,
) -> Monitor:
    """Discover and re-host brand assets (logo/hero/title/description) for a monitor."""
    monitor = _get_monitor(db, workspace_id, monitor_id)
    initial_url = monitor.url
    initial_brand = dict(getattr(monitor, "brand", None) or {})
    meta = fetch_brand_info(initial_url, backfill_homepage=True)
    # Download and upload brand assets before taking the row lock so up to
    # 60s of outbound I/O never holds a Postgres FOR UPDATE lock.
    brand = store_brand_assets(monitor, meta)
    # Re-query with FOR UPDATE rather than db.refresh so a concurrent delete
    # returns 404 (cleaning up our uploads) instead of raising InvalidRequestError.
    locked = db.scalar(
        select(Monitor)
        .where(Monitor.id == monitor_id, Monitor.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        delete_superseded_brand_assets(brand, initial_brand)
        raise HTTPException(status_code=404, detail="Monitor not found")
    if locked.url != initial_url:
        delete_superseded_brand_assets(brand, initial_brand)
        raise HTTPException(
            status_code=409,
            detail="Monitor URL changed while refreshing brand assets; retry.",
        )
    previous_brand = dict(getattr(locked, "brand", None) or {})
    for preview_key in ("preview_path", "preview_at"):
        if (
            brand.get(preview_key) == initial_brand.get(preview_key)
            and previous_brand.get(preview_key)
            and previous_brand.get(preview_key) != initial_brand.get(preview_key)
        ):
            brand[preview_key] = previous_brand[preview_key]
    for path_key, url_key in (("logo_path", "logo_url"), ("hero_path", "hero_url")):
        if (
            brand.get(path_key) == initial_brand.get(path_key)
            and previous_brand.get(path_key)
            and previous_brand.get(path_key) != initial_brand.get(path_key)
        ):
            brand[path_key] = previous_brand[path_key]
            brand[url_key] = previous_brand.get(url_key)
    try:
        locked.brand = brand
        db.commit()
    except Exception:
        db.rollback()
        delete_superseded_brand_assets(brand, previous_brand)
        raise
    delete_superseded_brand_assets(previous_brand, brand)
    db.refresh(locked)
    # Explicit user refresh: bypass the cooldown (the route is rate-limited).
    _enqueue_live_preview(locked.id, force=True)
    return locked


# Minimum seconds between live-preview captures for one monitor. Each capture
# launches Chromium against a user-supplied URL, so it is throttled per monitor.
LIVE_PREVIEW_COOLDOWN_SECONDS = 60


def _enqueue_live_preview(monitor_id: UUID, *, force: bool = False) -> bool:
    """Queue a live page screenshot for the monitor banner. Never raises.

    Returns True when a capture was queued, False when throttled or the queue
    is unavailable.
    """
    try:
        from app.services.domain_guard import _redis

        claimed = _redis().set(
            f"brand_preview_cooldown:{monitor_id}",
            "1",
            nx=True,
            ex=LIVE_PREVIEW_COOLDOWN_SECONDS,
        )
        if not claimed and not force:
            return False
    except Exception as exc:  # noqa: BLE001 - cooldown is advisory
        logger.debug("brand_preview_cooldown_unavailable error=%s", exc)
    try:
        enqueue_brand_preview.send(str(monitor_id))
    except Exception as exc:  # noqa: BLE001 - preview is optional enrichment
        logger.warning("brand_preview_enqueue_failed monitor_id=%s error=%s", monitor_id, exc)
        return False
    return True


@router.post(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/brand/preview",
    status_code=status.HTTP_202_ACCEPTED,
)
@limiter.limit("20/minute")
def refresh_monitor_live_preview(
    request: Request,
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: MemberWs,
) -> dict[str, bool]:
    """Queue a fresh live screenshot of the monitored page for the banner.

    The capture runs on the browser worker; clients re-fetch the monitor and
    read ``brand.preview_path`` / ``brand.preview_at`` once it lands.
    """
    monitor = _get_monitor(db, workspace_id, monitor_id)
    return {"queued": _enqueue_live_preview(monitor.id)}


@router.patch(
    "/workspaces/{workspace_id}/monitors/{monitor_id}",
    response_model=MonitorOut,
)
def update_monitor(
    workspace_id: UUID,
    monitor_id: UUID,
    body: MonitorUpdate,
    db: Db,
    principal: Principal,
    workspace: MemberWs,
) -> Monitor:
    monitor = _get_monitor(db, workspace_id, monitor_id)
    prev_enabled = bool(monitor.enabled)
    data = body.model_dump(exclude_unset=True)

    # Explicit JSON nulls are not the same as omitted fields. Reject them
    # before any setattr below can overwrite a non-nullable column.
    for _non_null_field in (
        "name",
        "mode",
        "timezone",
        "schedule_interval_minutes",
        "timeout_seconds",
        "max_response_bytes",
        "enabled",
        "js_required",
        "screenshots_enabled",
        "http_method",
    ):
        if _non_null_field in data and data[_non_null_field] is None:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=f"{_non_null_field} cannot be null",
            )

    if "schedule_interval_minutes" in data and data["schedule_interval_minutes"] is not None:
        _enforce_plan_min_interval(workspace, data["schedule_interval_minutes"])

    config_fields = {
        "url",
        "mode",
        "css_selector",
        "js_required",
        "wait_selector",
        "http_method",
        "request_headers",
        "request_body",
        "ignore_selectors",
        "ignore_regexes",
    }
    # Snapshot config fields before mutating so config_version only bumps when
    # a value actually changes (alert_config thresholds don't affect baseline).
    prev_config = {
        field: getattr(monitor, field, None)
        for field in config_fields
        if field != "request_headers"
    }
    prev_headers = (
        monitor.get_request_headers() if hasattr(monitor, "get_request_headers") else None
    )

    # Effective mode after this PATCH (body.mode may be absent from the payload).
    effective_mode = data.get("mode") or monitor.mode

    if "url" in data:
        if data["url"] is None:
            db.rollback()
            raise HTTPException(status_code=400, detail="url cannot be null")
        if effective_mode == "readme":
            data["url"] = _normalize_readme_url_or_400(str(data["url"]))
        else:
            raw_url = str(data["url"]).strip()
            if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
                db.rollback()
                raise HTTPException(
                    status_code=422,
                    detail="url must start with http:// or https:// (owner/repo only for readme mode)",
                )
            _validate_url_or_400(data["url"], resolve_dns=True)
    elif effective_mode == "readme" and "mode" in data:
        data["url"] = _normalize_readme_url_or_400(
            str(monitor.url),
            message_suffix=" — set the monitor's URL to a GitHub repository when switching it to readme mode",
        )

    # Brand assets (logo/hero/screenshot) belong to the old URL; drop them and
    # re-discover for the new one so the banner never shows another site's brand.
    url_changed = "url" in data and data["url"] != monitor.url
    if url_changed and _origin(str(data["url"])) != _origin(str(monitor.url)):
        has_stored_headers = bool(getattr(monitor, "request_headers_ciphertext", None)) or bool(
            callable(getattr(monitor, "get_request_headers", None))
            and monitor.get_request_headers()
        )
        if has_stored_headers and "request_headers" not in data:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=(
                    "Changing monitor URL origin requires re-entering or clearing request_headers"
                ),
            )
    old_brand_keys = brand_asset_keys(getattr(monitor, "brand", None)) if url_changed else []

    # Record changed field names before mutating ``data`` (header values are
    # never logged; only the field key is audited).
    audited_fields = sorted(data.keys())
    prev_track_stock = bool((getattr(monitor, "alert_config", None) or {}).get("track_stock"))
    explicit_non_empty_headers = bool(data.get("request_headers"))

    if "request_headers" in data:
        monitor.set_request_headers(data.pop("request_headers"))

    for key, value in data.items():
        if key == "tags":
            value = normalize_tags(value)
        setattr(monitor, key, value)

    if (
        not explicit_non_empty_headers
        and effective_mode in ("visual", "readme", "site_links", "security_scan")
        and getattr(monitor, "request_headers_ciphertext", None)
    ):
        monitor.set_request_headers(None)

    explicit_request_body = (
        "request_body" in data and data["request_body"] is not None and data["request_body"] != ""
    )
    if getattr(monitor, "http_method", "GET") == "GET" and not explicit_request_body:
        monitor.request_body = None

    if url_changed:
        monitor.brand = None

    if "schedule_interval_minutes" in data and data["schedule_interval_minutes"] is not None:
        monitor.base_interval_minutes = data["schedule_interval_minutes"]
        monitor.consecutive_unchanged = 0

    new_track_stock = bool((getattr(monitor, "alert_config", None) or {}).get("track_stock"))

    # --- merged-state validation -------------------------------------------
    # The schema validators only see the payload; these checks see the state
    # the monitor is actually about to be stored with.
    try:
        validate_json_wildcard_numeric_rules(
            effective_mode, monitor.css_selector, getattr(monitor, "alert_config", None)
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if effective_mode in ("list_items", "json_field"):
        if not (monitor.css_selector or "").strip():
            db.rollback()
            detail = "css_selector is required for list_items monitors"
            if effective_mode == "json_field":
                detail = (
                    "css_selector is required for json_field monitors "
                    "(a JSON path like $.data.price)"
                )
            raise HTTPException(status_code=400, detail=detail)
    if effective_mode == "visual":
        # Visual monitors always run through the browser worker and always
        # attach a screenshot to alerts (mirrors MonitorCreate).
        monitor.js_required = True
        monitor.screenshots_enabled = True
    if effective_mode in PLAIN_HTTP_MODES and monitor.js_required:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail=(
                f"{effective_mode} monitors fetch over plain HTTP; js_required is not supported"
            ),
        )
    effective_headers: dict[str, str] | None = (
        monitor.get_request_headers() if hasattr(monitor, "get_request_headers") else None
    )
    try:
        validate_http_request_policy(
            mode=effective_mode,
            url=getattr(monitor, "url", None),
            js_required=getattr(monitor, "js_required", False),
            http_method=getattr(monitor, "http_method", "GET"),
            request_body=getattr(monitor, "request_body", None),
            request_headers=effective_headers,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    bumps_config = (
        prev_track_stock != new_track_stock
        or (prev_headers or None) != (effective_headers or None)
        or any(prev_config[field] != getattr(monitor, field, None) for field in prev_config)
    )

    if bumps_config:
        monitor.config_version += 1
        db.add(
            MonitorConfigVersion(
                monitor_id=monitor.id,
                version=monitor.config_version,
                url=monitor.url,
                mode=monitor.mode,
                css_selector=monitor.css_selector,
            )
        )

    # PATCH re-enabling a paused monitor should schedule next run promptly
    # (parity with POST /resume which sets next_run_at = now + 5s).
    if "enabled" in data and data["enabled"] and not prev_enabled:
        monitor.next_run_at = datetime.now(UTC) + timedelta(seconds=5)

    # write_audit flushes internally so the update and audit row commit together.
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitor.updated",
        resource_type="monitor",
        resource_id=str(monitor_id),
        meta={
            "fields": audited_fields,
            "config_version": monitor.config_version,
        },
    )
    db.commit()
    db.refresh(monitor)
    for obj_key in old_brand_keys:
        try:
            delete_object(obj_key)
        except StorageError as exc:
            logger.debug("brand_asset_delete_failed key=%s error=%s", obj_key, exc)
    if url_changed:
        enqueue_brand_enrichment_for([str(monitor.id)])
    return monitor


def _purge_monitor_rows(db: Session, workspace_id: UUID, monitor: Monitor) -> list[str]:
    """Collect storage keys and bulk-delete a monitor's DB rows."""
    mid = monitor.id
    object_keys: list[str] = brand_asset_keys(getattr(monitor, "brand", None))
    snapshots = db.scalars(
        select(Snapshot).where(
            Snapshot.monitor_id == mid,
            Snapshot.workspace_id == workspace_id,
        )
    ).all()
    for snap in snapshots:
        for obj_key in (snap.raw_object_key, getattr(snap, "text_object_key", None)):
            if obj_key:
                object_keys.append(obj_key)
        run_id = getattr(snap, "run_id", None)
        if run_id:
            object_keys.append(f"screenshots/{mid}/{run_id}.png")

    # Bulk SQL only — disable session sync so SA does not try to NULL out
    # non-nullable monitor_id FKs on in-session relationship state.
    sync_off = {"synchronize_session": False}
    for bulk_stmt in (
        sa_delete(ChangeEvent).where(ChangeEvent.monitor_id == mid),
        sa_update(MonitorRun).where(MonitorRun.monitor_id == mid).values(snapshot_id=None),
        sa_delete(MonitorRun).where(MonitorRun.monitor_id == mid),
        sa_delete(Snapshot).where(Snapshot.monitor_id == mid),
        sa_delete(MonitorConfigVersion).where(MonitorConfigVersion.monitor_id == mid),
        sa_delete(Monitor).where(Monitor.id == mid),
    ):
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        db.execute(bulk_stmt, execution_options=sync_off)
    return object_keys


def _collect_prefix_keys(prefix: str, seen_keys: set[str], out: list[str]) -> None:
    """Best-effort collection of storage keys under one monitor prefix."""
    from app.services import storage

    try:
        if storage._use_local():
            prefix_dir = storage._local_root().joinpath(*prefix.strip("/").split("/"))
            if not prefix_dir.is_dir():
                return
            for entry in prefix_dir.iterdir():
                if entry.is_file():
                    key = f"{prefix}{entry.name}"
                    if key not in seen_keys:
                        seen_keys.add(key)
                        out.append(key)
            return

        client = storage._client()
        bucket = storage._bucket_for(prefix)
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents") or ():
                key = obj.get("Key")
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    out.append(key)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup after DB commit
        logger.debug("monitor_prefix_sweep_failed prefix=%s error=%s", prefix, exc)


def _sweep_monitor_prefix(prefix: str, seen_keys: set[str]) -> None:
    """Best-effort sweep of one monitor object prefix for orphaned files.

    Used for ``screenshots/{monitor_id}/`` (run_id became NULL) and
    ``brand-assets/{monitor_id}/`` (a logo/hero was replaced by one with a
    different extension, so its key is no longer in the current brand dict).
    """
    keys: list[str] = []
    _collect_prefix_keys(prefix, seen_keys, keys)
    if keys:
        delete_objects(keys, fallback_fn=delete_object)


def _delete_monitor_storage_objects(monitor_ids: list[UUID], object_keys: list[str]) -> None:
    seen_keys: set[str] = set()
    keys_to_delete: list[str] = []
    for obj_key in object_keys:
        if obj_key not in seen_keys:
            seen_keys.add(obj_key)
            keys_to_delete.append(obj_key)
    for mid in monitor_ids:
        _collect_prefix_keys(f"screenshots/{mid}/", seen_keys, keys_to_delete)
        _collect_prefix_keys(f"brand-assets/{mid}/", seen_keys, keys_to_delete)
    if keys_to_delete:
        delete_objects(keys_to_delete, fallback_fn=delete_object)


@router.delete(
    "/workspaces/{workspace_id}/monitors/{monitor_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_monitor(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> None:
    """Delete a monitor and dependent rows.

    Use bulk SQL deletes so SQLAlchemy does not try to NULL out non-nullable
    monitor_id FKs via relationship handling when removing the parent.
    """
    monitor = _get_monitor(db, workspace_id, monitor_id)
    mid = monitor.id
    monitor_name = monitor.name

    # Collect storage keys now, but only delete them AFTER the DB commit
    # succeeds: a rolled-back delete must not leave dangling DB references.
    object_keys = _purge_monitor_rows(db, workspace_id, monitor)
    db.expunge_all()
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitor.deleted",
        resource_type="monitor",
        resource_id=str(monitor_id),
        meta={"name": monitor_name},
    )
    db.commit()
    _delete_monitor_storage_objects([mid], object_keys)


def _set_monitor_enabled(
    db: Session,
    workspace_id: UUID,
    monitor_id: UUID,
    principal: AuthPrincipal,
    *,
    enabled: bool,
) -> Monitor:
    monitor = _get_monitor(db, workspace_id, monitor_id)
    monitor.enabled = enabled
    if enabled:
        monitor.next_run_at = datetime.now(UTC) + timedelta(seconds=5)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitor.resumed" if enabled else "monitor.paused",
        resource_type="monitor",
        resource_id=str(monitor_id),
        meta={"enabled": enabled},
    )
    db.commit()
    db.refresh(monitor)
    return monitor


@router.post(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/pause",
    response_model=MonitorOut,
)
def pause_monitor(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> Monitor:
    return _set_monitor_enabled(db, workspace_id, monitor_id, principal, enabled=False)


@router.post(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/resume",
    response_model=MonitorOut,
)
def resume_monitor(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> Monitor:
    return _set_monitor_enabled(db, workspace_id, monitor_id, principal, enabled=True)


class BulkActionIn(BaseModel):
    monitor_ids: list[UUID] = Field(min_length=1, max_length=100)
    action: str = Field(description="pause | resume | delete")

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        if v not in ("pause", "resume", "delete"):
            raise ValueError("action must be pause, resume, or delete")
        return v


@router.post("/workspaces/{workspace_id}/monitors/bulk")
@limiter.limit("20/minute")
def bulk_action(
    request: Request,
    workspace_id: UUID,
    body: BulkActionIn,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> dict:
    monitors = db.scalars(
        select(Monitor).where(
            Monitor.workspace_id == workspace_id, Monitor.id.in_(body.monitor_ids)
        )
    ).all()
    found_ids = {m.id for m in monitors}
    missing = [str(mid) for mid in body.monitor_ids if mid not in found_ids]
    monitor_ids = [str(m.id) for m in monitors]
    if body.action == "pause":
        for m in monitors:
            m.enabled = False
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=principal,
            action="monitor.bulk_pause",
            resource_type="monitor",
            meta={"action": "pause", "monitor_ids": monitor_ids},
        )
        db.commit()
        return {"updated": len(monitors), "missing": missing}
    if body.action == "resume":
        now = datetime.now(UTC) + timedelta(seconds=5)
        for m in monitors:
            m.enabled = True
            m.next_run_at = now
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=principal,
            action="monitor.bulk_resume",
            resource_type="monitor",
            meta={"action": "resume", "monitor_ids": monitor_ids},
        )
        db.commit()
        return {"updated": len(monitors), "missing": missing}
    # delete: collect storage keys now, remove them only after the DB commit.
    object_keys: list[str] = []
    deleted_mids: list[UUID] = []
    for m in monitors:
        deleted_mids.append(m.id)
        object_keys.extend(_purge_monitor_rows(db, workspace_id, m))
    db.expunge_all()
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitor.bulk_delete",
        resource_type="monitor",
        meta={"action": "delete", "monitor_ids": monitor_ids},
    )
    db.commit()
    _delete_monitor_storage_objects(deleted_mids, object_keys)
    return {"deleted": len(monitors), "missing": missing}


def _set_all_monitors_enabled(
    db: Session,
    workspace_id: UUID,
    principal: AuthPrincipal,
    *,
    enabled: bool,
) -> dict:
    values: dict[str, object] = {"enabled": enabled}
    if enabled:
        values["next_run_at"] = datetime.now(UTC) + timedelta(seconds=5)
    res = db.execute(
        sa_update(Monitor)
        .where(Monitor.workspace_id == workspace_id, Monitor.enabled.is_(not enabled))
        .values(**values)
    )
    updated = getattr(res, "rowcount", 0)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitor.resume_all" if enabled else "monitor.pause_all",
        resource_type="monitor",
        meta={"updated": updated},
    )
    db.commit()
    return {"updated": updated}


@router.post("/workspaces/{workspace_id}/monitors/pause-all")
@limiter.limit("20/minute")
def pause_all_monitors(
    request: Request,
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> dict:
    """Disable every monitor in the workspace (bulk pause, persisted to the DB)."""
    return _set_all_monitors_enabled(db, workspace_id, principal, enabled=False)


@router.post("/workspaces/{workspace_id}/monitors/resume-all")
@limiter.limit("20/minute")
def resume_all_monitors(
    request: Request,
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> dict:
    """Re-enable every paused monitor and schedule their next run promptly."""
    return _set_all_monitors_enabled(db, workspace_id, principal, enabled=True)


@router.post(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/run",
    response_model=ManualRunOut,
    status_code=status.HTTP_202_ACCEPTED,
)
@limiter.limit("10/minute")
def manual_run(
    request: Request,
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: MemberWs,
) -> ManualRunOut:
    def _do() -> ManualRunOut:
        monitor = _get_monitor(db, workspace_id, monitor_id)
        db.execute(select(Monitor.id).where(Monitor.id == monitor.id).with_for_update())

        now = datetime.now(UTC)
        needs_browser = monitor_needs_browser(monitor)

        active = db.scalar(
            select(MonitorRun)
            .where(
                MonitorRun.monitor_id == monitor.id,
                MonitorRun.status.in_(
                    [RunStatus.SCHEDULED.value, RunStatus.QUEUED.value, RunStatus.RUNNING.value]
                ),
            )
            .order_by(MonitorRun.created_at.desc())
            .limit(1)
        )
        if active is not None:
            age_ref = active.started_at or active.queued_at or active.created_at or now
            if age_ref.tzinfo is None:
                age_ref = age_ref.replace(tzinfo=UTC)
            age = now - age_ref
            # Lost queue message after worker restart: re-enqueue the same run.
            if active.status == RunStatus.QUEUED.value and age >= timedelta(seconds=90):
                if not getattr(active, "quota_reserved", False):
                    try:
                        assert_can_run_check(db, workspace_id)
                    except QuotaExceeded as exc:
                        raise HTTPException(status_code=429, detail=str(exc)) from exc
                # The stuck-run reaper fails QUEUED runs older than two minutes,
                # keyed on queued_at. Refresh and persist it BEFORE re-publishing,
                # or the reaper can instantly kill the run we just re-queued.
                active.queued_at = now
                db.commit()
                try:
                    enqueue_check(str(active.id), needs_browser=needs_browser)
                except Exception:  # noqa: BLE001 - DB row is committed; reaper recovers
                    logger.warning(
                        "manual_requeue_enqueue_failed run_id=%s", active.id, exc_info=True
                    )
                return ManualRunOut(
                    run_id=active.id,
                    status=active.status,
                    message="Re-queued stuck run (worker may have been offline)",
                )
            # Stale running job: fail it so a new check can start.
            if active.status == RunStatus.RUNNING.value and age >= timedelta(minutes=5):
                transition = db.execute(
                    sa_update(MonitorRun)
                    .where(
                        MonitorRun.id == active.id,
                        MonitorRun.status == RunStatus.RUNNING.value,
                    )
                    .values(
                        status=RunStatus.FAILED.value,
                        error_code="timeout_reaped",
                        error_message="Previous run stuck in RUNNING; reaped before manual retry.",
                        finished_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                # rowcount exists on CursorResult; the Result stub omits it.
                if transition.rowcount != 1:  # type: ignore[attr-defined]
                    db.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="Monitor already has an active run. Wait a moment or retry shortly.",
                    )
            else:
                raise HTTPException(
                    status_code=409,
                    detail="Monitor already has an active run. Wait a moment or retry shortly.",
                )

        if not try_reserve_check_slot(db, workspace_id):
            db.rollback()
            raise HTTPException(status_code=429, detail="Daily check quota exceeded")

        run = MonitorRun(
            monitor_id=monitor.id,
            workspace_id=workspace_id,
            config_version=monitor.config_version,
            idempotency_key=f"manual:{monitor.id}:{uuid4().hex}",
            scheduled_at=now,
            queued_at=now,
            status=RunStatus.QUEUED.value,
            attempt=1,
            quota_reserved=True,
        )
        db.add(run)
        db.commit()
        db.refresh(run)

        try:
            enqueue_check(str(run.id), needs_browser=needs_browser)
        except Exception:  # noqa: BLE001 - DB row is committed; reaper recovers
            logger.warning("manual_run_enqueue_failed run_id=%s", run.id, exc_info=True)
        return ManualRunOut(run_id=run.id, status=run.status, message="Check enqueued")

    # The scheduler and the manual-run endpoint both insert into monitor_runs
    # while holding overlapping locks (scheduler: FOR UPDATE on claimed monitors;
    # manual run: usage-counter + FK key-share on the same monitor row). When
    # both fire for the same monitor simultaneously Postgres raises
    # DeadlockDetected. It is transient, so roll back and retry a few times
    # instead of surfacing a 500 to the user.
    last_error: OperationalError | None = None
    for attempt in range(4):
        try:
            return _do()
        except OperationalError as exc:
            db.rollback()
            # NOTE: keep boolean operators out of this handler
            # (no-boolean-in-except scans the entire except subtree).
            if attempt >= 3:
                raise
            if "deadlock" not in str(exc).lower():
                raise
            last_error = exc
            time.sleep(0.05 * (attempt + 1))
    assert last_error is not None
    raise last_error
