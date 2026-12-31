"""Run, change, alert, and snapshot history for monitors.

Split out of :mod:`app.routers.monitors`: these handlers only read history that
the pipeline and scheduler wrote, so they change for different reasons than
monitor CRUD and the operational endpoints (run-now, pause, delete).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, literal_column, select
from sqlalchemy import update as sa_update

from app.auth import (
    ROLE_RANK,
    AuthPrincipal,
    get_current_principal,
)
from app.models import ChangeEvent, Monitor, MonitorRun, Snapshot
from app.models.entities import LIST_DIFF_MODES, VALUE_MODES
from app.rate_limit import limiter
from app.schemas import (
    AlertInboxItem,
    AlertsSummary,
    ChangeActivityOut,
    ChangeEventDetail,
    ChangeEventOut,
    MonitorRunDetailOut,
    MonitorRunOut,
    NoiseFeedbackIn,
    ReadStateIn,
    RunLogPage,
    SnapshotAccessOut,
    ValueHistoryOut,
)
from app.services.branding import is_screenshot_asset_key, sign_screenshot_asset_url
from app.services.diffing import unified_diff
from app.services.pipeline import SNAPSHOT_DB_PREVIEW_CHARS
from app.services.run_logs import build_run_log_filters, change_ids_for_runs, run_log_out
from app.services.storage import StorageError, get_bytes, object_exists, presigned_get_url
from app.services.structured import (
    PREVIEW_TRUNCATION_MARKER,
    diff_lists,
    items_from_normalized,
    strip_item_identities,
    strip_preview_marker,
)
from app.services.usage import usage_snapshot

from .monitors import AnyWs, Db, MemberWs, _get_monitor

router = APIRouter(prefix="/api/v1", tags=["monitors"])

logger = logging.getLogger(__name__)

# Cap how much snapshot text is decoded and returned / diffed in one response so
# a very large page cannot balloon memory or produce a multi-MB payload.
MAX_RESPONSE_TEXT_CHARS = 1_000_000
_TEXT_TRUNCATED_MARKER = "\n…[text truncated]\n"


def _cap_text(text: str | None) -> str | None:
    """Truncate snapshot text before it is diffed / returned in a response."""
    if text is None:
        return None
    if len(text) <= MAX_RESPONSE_TEXT_CHARS:
        return text
    return text[:MAX_RESPONSE_TEXT_CHARS] + _TEXT_TRUNCATED_MARKER


def _read_snapshot_text(
    snap: Snapshot, log_context: str, *, strict_inline_bound: bool = False
) -> tuple[str, bool]:
    key = getattr(snap, "text_object_key", None)
    if key:
        stored = get_bytes(key)
        if stored is not None:
            return stored.decode("utf-8", errors="replace"), False
        logger.warning(
            "snapshot_text_storage_miss key=%s snapshot_id=%s falling_back_to_%s",
            key,
            snap.id,
            log_context,
        )
        text = snap.normalized_text or ""
        truncated = bool(text and len(text) >= SNAPSHOT_DB_PREVIEW_CHARS)
        if truncated:
            text = text + "\n" + PREVIEW_TRUNCATION_MARKER
        return text, truncated

    text = snap.normalized_text or ""
    truncated = bool(
        text
        and (
            len(text) > SNAPSHOT_DB_PREVIEW_CHARS
            if strict_inline_bound
            else len(text) >= SNAPSHOT_DB_PREVIEW_CHARS
        )
    )
    if truncated and strict_inline_bound:
        text = text + "\n" + PREVIEW_TRUNCATION_MARKER
    return text, truncated


class AskChangeIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)

    @field_validator("prompt")
    @classmethod
    def normalize_prompt(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("prompt must not be blank")
        return value


class AskChangeOut(BaseModel):
    text: str
    model: str
    tokens_used: int


def _resolve_screenshot_url(
    monitor_id: UUID,
    run_id: UUID | None,
    raw_object_key: str | None = None,
) -> str | None:
    key: str | None = None
    if raw_object_key and is_screenshot_asset_key(raw_object_key):
        key = raw_object_key
    elif run_id is not None:
        key = f"screenshots/{monitor_id}/{run_id}.png"
    if key is None:
        return None
    try:
        return presigned_get_url(key, expires_in=3600)
    except StorageError:
        pass
    return sign_screenshot_asset_url(key, expires_in=3600)


@router.get(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/runs",
    response_model=list[MonitorRunOut],
)
def list_runs(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: AnyWs,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[MonitorRunOut]:
    monitor = _get_monitor(db, workspace_id, monitor_id)
    rows = list(
        db.scalars(
            select(MonitorRun)
            .where(
                MonitorRun.monitor_id == monitor_id,
                MonitorRun.workspace_id == workspace_id,
            )
            .order_by(MonitorRun.created_at.desc())
            .limit(limit)
        ).all()
    )
    has_shots = monitor.mode == "visual" or bool(monitor.screenshots_enabled)
    out: list[MonitorRunOut] = []
    for r in rows:
        item = MonitorRunOut.model_validate(r)
        if has_shots and r.status == "succeeded":
            item.screenshot_url = sign_screenshot_asset_url(
                f"screenshots/{monitor_id}/{r.id}.png", expires_in=3600
            )
        out.append(item)
    return out


@router.get(
    "/workspaces/{workspace_id}/runs/{run_id}",
    response_model=MonitorRunDetailOut,
)
def get_run(
    workspace_id: UUID,
    run_id: UUID,
    db: Db,
    _workspace: AnyWs,
) -> MonitorRunDetailOut:
    run = db.scalar(
        select(MonitorRun).where(MonitorRun.id == run_id, MonitorRun.workspace_id == workspace_id)
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    monitor = db.get(Monitor, run.monitor_id)
    change_id = db.scalar(
        select(ChangeEvent.id).where(
            ChangeEvent.run_id == run.id, ChangeEvent.workspace_id == workspace_id
        )
    )
    return run_log_out(run, monitor, change_id=change_id, changed=change_id is not None)


@router.get("/workspaces/{workspace_id}/runs", response_model=RunLogPage)
def list_run_logs(
    workspace_id: UUID,
    db: Db,
    _workspace: AnyWs,
    monitor_id: UUID | None = Query(default=None),
    outcome: str = Query(default="all"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> RunLogPage:
    """Workspace-wide check history across all monitors, newest first.

    `outcome` filters success / failed / changed (produced a change event);
    `date_from` / `date_to` are inclusive YYYY-MM-DD days (UTC).
    """
    try:
        conds = build_run_log_filters(
            workspace_id,
            monitor_id=monitor_id,
            outcome=outcome,
            date_from=date_from,
            date_to=date_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    total = db.scalar(select(func.count()).select_from(MonitorRun).where(*conds)) or 0
    rows = db.execute(
        select(MonitorRun, Monitor)
        .join(Monitor, Monitor.id == MonitorRun.monitor_id)
        .where(*conds)
        .order_by(MonitorRun.created_at.desc(), MonitorRun.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    change_map = change_ids_for_runs(db, workspace_id, [run.id for run, _monitor in rows])
    items = [
        run_log_out(
            run,
            monitor,
            change_id=change_map.get(run.id),
            changed=run.id in change_map,
        )
        for run, monitor in rows
    ]
    return RunLogPage(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/changes",
    response_model=list[ChangeEventOut],
)
def list_changes(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: AnyWs,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[ChangeEventOut]:
    monitor = _get_monitor(db, workspace_id, monitor_id)
    rows = list(
        db.scalars(
            select(ChangeEvent)
            .where(
                ChangeEvent.monitor_id == monitor_id,
                ChangeEvent.workspace_id == workspace_id,
            )
            .order_by(ChangeEvent.created_at.desc())
            .limit(limit)
        ).all()
    )
    has_shots = monitor.mode == "visual" or bool(monitor.screenshots_enabled)
    out: list[ChangeEventOut] = []
    for c in rows:
        item = ChangeEventOut.model_validate(c)
        if has_shots and c.run_id is not None:
            item.screenshot_url = sign_screenshot_asset_url(
                f"screenshots/{monitor_id}/{c.run_id}.png", expires_in=3600
            )
        out.append(item)
    return out


@router.get(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/value-history",
    response_model=ValueHistoryOut,
)
def value_history(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: AnyWs,
    limit: int = Query(default=100, ge=2, le=500),
    principal: AuthPrincipal | None = Depends(get_current_principal),
) -> ValueHistoryOut:
    """Chartable value series for ``product_price`` / ``json_field`` monitors.

    Parses each stored snapshot's normalized text server-side (same parser as
    conditional thresholds) and returns oldest-first ``(t, value)`` points.
    Other modes return an empty series — no error, so the UI can call it
    blindly.
    """
    import math

    from app.schemas import ValuePoint
    from app.services.conditional import parse_monitor_value

    monitor = _get_monitor(db, workspace_id, monitor_id)
    if monitor.mode not in VALUE_MODES:
        return ValueHistoryOut(monitor_id=monitor.id, mode=monitor.mode, points=[])
    rows = list(
        db.execute(
            select(
                Snapshot.id,
                Snapshot.created_at,
                Snapshot.parsed_value,
                Snapshot.parsed_value_mode,
            )
            .where(
                Snapshot.monitor_id == monitor_id,
                Snapshot.workspace_id == workspace_id,
            )
            .order_by(Snapshot.created_at.desc())
            .limit(limit)
        ).all()
    )
    # Lazy backfill for snapshots written before Snapshot.parsed_value existed,
    # or parsed under a different value mode (e.g., json_field -> product_price).
    # Current checks populate parsed_value and parsed_value_mode at ingest time
    # so normal chart loads never pull or regex-parse 50k text blobs, including
    # unparseable rows whose parsed_value stays NULL for that mode.
    missing_ids = [
        snap_id for snap_id, _created_at, _pv, pv_mode in rows if pv_mode != monitor.mode
    ]
    fallback_values: dict[UUID, float | None] = {}
    if missing_ids:
        text_rows = db.execute(
            select(Snapshot.id, Snapshot.normalized_text).where(Snapshot.id.in_(missing_ids))
        ).all()
        backfill_rows: list[dict[str, object]] = []
        for snap_id, text in text_rows:
            v = parse_monitor_value(text or "", monitor.mode)
            finite_val = v if (v is not None and math.isfinite(v)) else None
            fallback_values[snap_id] = finite_val
            backfill_rows.append(
                {
                    "id": snap_id,
                    "parsed_value": finite_val,
                    "parsed_value_mode": monitor.mode,
                }
            )
        can_persist_backfill = (
            not isinstance(principal, AuthPrincipal)
            or ROLE_RANK.get(principal.role_hint or "viewer", 0) >= ROLE_RANK["member"]
        )
        if backfill_rows and can_persist_backfill:
            # pi-lens-ignore: python-sql-injection - ORM Core bulk update, params bound
            db.execute(sa_update(Snapshot), backfill_rows)
            db.commit()

    points = []
    for snap_id, created_at, pv, pv_mode in reversed(rows):
        v = fallback_values.get(snap_id) if pv_mode != monitor.mode else pv
        if v is not None and math.isfinite(v) and created_at is not None:
            points.append(ValuePoint(t=created_at, value=v))
    return ValueHistoryOut(monitor_id=monitor.id, mode=monitor.mode, points=points)


UNCATEGORIZED_ACTIVITY = "uncategorized"


def _bucket_activity(
    rows: Sequence[tuple],
    start_day,
    days: int,
) -> tuple[list[int], list[dict[str, int]]]:
    """Bucket (day_or_ts, category[, count]) rows into per-day counts + per-day
    category maps (oldest first). Pure — unit-testable."""
    from datetime import date as _date

    counts = [0] * days
    per_day: list[dict[str, int]] = [{} for _ in range(days)]
    for row in rows:
        ts, cat = row[0], row[1]
        n = int(row[2]) if len(row) > 2 else 1
        if ts is None:
            continue
        if isinstance(ts, str):
            row_day = _date.fromisoformat(ts[:10])
        elif isinstance(ts, datetime):
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            row_day = ts.astimezone(UTC).date()
        else:
            row_day = ts
        day_index = (row_day - start_day).days
        if 0 <= day_index < days:
            counts[day_index] += n
            key = cat or UNCATEGORIZED_ACTIVITY
            per_day[day_index][key] = per_day[day_index].get(key, 0) + n
    return counts, per_day


@router.get(
    "/workspaces/{workspace_id}/changes/activity",
    response_model=ChangeActivityOut,
)
def change_activity(
    workspace_id: UUID,
    db: Db,
    _workspace: AnyWs,
    days: int = Query(default=14, ge=1, le=90),
    include_noise: bool = Query(default=False),
) -> ChangeActivityOut:
    """Per-day change counts for the trailing `days` UTC days (oldest first).

    Counts every change event in range — unlike the dashboard's old
    latest-change-only client bucketing which capped at 1 per monitor.
    Noise is excluded unless `include_noise=true` (parity with the alerts inbox).
    Each bucket also carries a per-category breakdown for stacked bars.
    """
    from app.schemas import ChangeActivityDay

    now = datetime.now(UTC)
    today = now.date()
    start_day = today - timedelta(days=days - 1)
    start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=UTC)

    get_bind = getattr(db, "get_bind", None)
    bind = get_bind() if callable(get_bind) else None
    dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
    if dialect_name == "sqlite":
        day_expr = func.date(ChangeEvent.created_at)
    else:
        day_expr = func.date(func.timezone(literal_column("'UTC'"), ChangeEvent.created_at))
    q = select(day_expr, ChangeEvent.change_category, func.count()).where(
        ChangeEvent.workspace_id == workspace_id,
        ChangeEvent.created_at >= start_dt,
    )
    if not include_noise:
        q = q.where(ChangeEvent.is_noise.is_(False))
    q = q.group_by(day_expr, ChangeEvent.change_category)
    rows = [tuple(r) for r in db.execute(q).all()]

    counts, per_day = _bucket_activity(rows, start_day, days)
    totals: dict[str, int] = {}
    for day_map in per_day:
        for key, value in day_map.items():
            totals[key] = totals.get(key, 0) + value
    categories = sorted(
        totals,
        key=lambda k: (k == UNCATEGORIZED_ACTIVITY, -totals[k], k),
    )

    buckets = [
        ChangeActivityDay(
            date=(start_day + timedelta(days=i)).isoformat(),
            count=counts[i],
            by_category=per_day[i],
        )
        for i in range(days)
    ]
    return ChangeActivityOut(
        days=days,
        total=sum(counts),
        start_date=start_day.isoformat(),
        end_date=today.isoformat(),
        counts=counts,
        buckets=buckets,
        categories=categories,
    )


@router.get(
    "/workspaces/{workspace_id}/changes/{change_id}",
    response_model=ChangeEventDetail,
)
def get_change(
    workspace_id: UUID,
    change_id: UUID,
    db: Db,
    _workspace: AnyWs,
) -> ChangeEventDetail:
    change = db.scalar(
        select(ChangeEvent).where(
            ChangeEvent.id == change_id,
            ChangeEvent.workspace_id == workspace_id,
        )
    )
    if change is None:
        raise HTTPException(status_code=404, detail="Change event not found")

    # Track whether we had to fall back to truncated DB preview due to storage miss
    prev_truncated = False
    new_truncated = False
    prev_text = None
    new_text = None
    prev_run_id = None
    prev_raw_key: str | None = None
    new_raw_key: str | None = None
    if change.previous_snapshot_id:
        prev = db.get(Snapshot, change.previous_snapshot_id)
        if prev and prev.workspace_id == workspace_id:
            prev_run_id = prev.run_id
            prev_raw_key = getattr(prev, "raw_object_key", None)
            prev_text, prev_truncated = _read_snapshot_text(prev, "db_preview_change")

    new_snap = db.get(Snapshot, change.new_snapshot_id)
    if new_snap and new_snap.workspace_id == workspace_id:
        new_raw_key = getattr(new_snap, "raw_object_key", None)
        new_text, new_truncated = _read_snapshot_text(new_snap, "db_preview_change")

    prev_text = _cap_text(prev_text)
    new_text = _cap_text(new_text)

    monitor = db.get(Monitor, change.monitor_id)
    mode = monitor.mode if monitor is not None else None

    diff = None
    if mode == "visual" and prev_text is not None and new_text is not None:
        from app.config import get_settings
        from app.services.pipeline import _visual_region_change, _visual_thresholds
        from app.services.visual import visual_diff_summary

        region_change = _visual_region_change(
            prev_text, new_text, monitor.css_selector if monitor is not None else None
        )
        if region_change is not None:
            diff = region_change[1]
        else:
            settings = get_settings()
            if monitor is not None:
                ahash_threshold, phash_threshold = _visual_thresholds(monitor, settings)
            else:
                ahash_threshold = settings.visual_ahash_threshold
                phash_threshold = settings.visual_phash_threshold
            recorded_thresh = re.search(
                r"\b(phash|ahash)\b[^)]*\bthreshold=(\d+)",
                change.diff_summary or "",
            )
            if recorded_thresh is not None:
                metric_kind = recorded_thresh.group(1)
                metric_val = int(recorded_thresh.group(2))
                if metric_kind == "phash":
                    phash_threshold = metric_val
                else:
                    ahash_threshold = metric_val
            _v_summary, v_diff = visual_diff_summary(
                prev_text,
                new_text,
                threshold=ahash_threshold,
                phash_threshold=phash_threshold,
            )
            diff = v_diff
    elif mode in LIST_DIFF_MODES and prev_text is not None and new_text is not None:
        if prev_truncated:
            # Degraded: previous full list unavailable, avoid fabricating item-level diff
            diff = "(item-level diff skipped: previous text truncated)"
        else:
            # List modes: render the +/- item diff (consistent with alert-time
            # rendering). A raw unified diff would double-prefix stored
            # "- item" lines as "- - item".
            ld = diff_lists(
                items_from_normalized(strip_preview_marker(prev_text)),
                items_from_normalized(strip_preview_marker(new_text)),
                mode=mode,
            )
            diff = ld.as_text_diff()
    elif prev_text is not None and new_text is not None:
        if prev_truncated or new_truncated:
            logger.warning(
                "change_diff_degraded_truncated change_id=%s prev_truncated=%s new_truncated=%s",
                change.id,
                prev_truncated,
                new_truncated,
            )
        diff = unified_diff(prev_text, new_text)
    elif new_text is not None:
        diff = unified_diff("", new_text)

    if prev_text is not None:
        prev_text = strip_item_identities(prev_text)
    if new_text is not None:
        new_text = strip_item_identities(new_text)

    has_shots = mode == "visual" or (monitor is not None and bool(monitor.screenshots_enabled))
    screenshot_url = (
        _resolve_screenshot_url(change.monitor_id, change.run_id, new_raw_key)
        if (has_shots or is_screenshot_asset_key(new_raw_key))
        else None
    )
    previous_screenshot_url = (
        _resolve_screenshot_url(change.monitor_id, prev_run_id, prev_raw_key)
        if (has_shots or is_screenshot_asset_key(prev_raw_key))
        else None
    )
    diff_screenshot_url: str | None = None
    if mode == "visual" and change.run_id is not None:
        diff_key = f"screenshots/{change.monitor_id}/{change.run_id}.diff.png"
        try:
            diff_exists = object_exists(diff_key)
        except Exception:  # noqa: BLE001 - storage blip must not break change detail
            logger.warning("change_diff_exists_check_failed key=%s", diff_key, exc_info=True)
            diff_exists = False
        if diff_exists:
            diff_screenshot_url = _resolve_screenshot_url(
                change.monitor_id, change.run_id, diff_key
            )

    return ChangeEventDetail(
        id=change.id,
        workspace_id=change.workspace_id,
        monitor_id=change.monitor_id,
        run_id=change.run_id,
        previous_run_id=prev_run_id,
        previous_snapshot_id=change.previous_snapshot_id,
        new_snapshot_id=change.new_snapshot_id,
        previous_hash=change.previous_hash,
        new_hash=change.new_hash,
        diff_summary=change.diff_summary,
        ai_summary=change.ai_summary,
        change_category=change.change_category,
        title=change.title,
        impact=change.impact,
        confidence=change.confidence,
        is_noise=bool(change.is_noise),
        is_read=bool(getattr(change, "is_read", False)),
        screenshot_url=screenshot_url,
        previous_screenshot_url=previous_screenshot_url,
        diff_screenshot_url=diff_screenshot_url,
        created_at=change.created_at,
        diff=diff,
        previous_text=prev_text,
        new_text=new_text,
        mode=mode,
    )


@router.post(
    "/workspaces/{workspace_id}/changes/{change_id}/ask-ai",
    response_model=AskChangeOut,
)
@limiter.limit("5/minute")
def ask_change(
    request: Request,
    workspace_id: UUID,
    change_id: UUID,
    body: AskChangeIn,
    db: Db,
    workspace: MemberWs,
) -> AskChangeOut:
    """Answer a question about an authorized change using its server-side diff."""
    from app.config import get_settings
    from app.services.ai_summary import ask_about_change, workspace_llm_config
    from app.services.usage import (
        QuotaExceeded,
        reconcile_ai_tokens,
        try_reserve_ai_tokens_for_counter,
    )

    settings = get_settings()
    if not settings.ai_summaries_enabled or not workspace.ai_summaries_enabled:
        raise HTTPException(status_code=409, detail="AI is disabled for this workspace")

    try:
        llm_cfg = workspace_llm_config(workspace)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid workspace LLM provider: {exc}",
        ) from exc
    if llm_cfg is None and not settings.llm_api_key:
        raise HTTPException(status_code=409, detail="No LLM API key is configured")

    change = db.scalar(
        select(ChangeEvent).where(
            ChangeEvent.id == change_id,
            ChangeEvent.workspace_id == workspace_id,
        )
    )
    if change is None:
        raise HTTPException(status_code=404, detail="Change event not found")
    monitor = db.get(Monitor, change.monitor_id)
    if monitor is None or monitor.workspace_id != workspace_id:
        raise HTTPException(status_code=404, detail="Monitor not found")
    mode = monitor.mode
    if mode == "visual":
        raise HTTPException(
            status_code=400,
            detail="Ask AI is not available for visual screenshot monitors",
        )

    # Load only the diff text (avoid screenshot existence checks and URL signing).
    prev_text: str | None = None
    new_text: str | None = None
    prev_truncated = False
    if change.previous_snapshot_id:
        prev_snap = db.get(Snapshot, change.previous_snapshot_id)
        if prev_snap and prev_snap.workspace_id == workspace_id:
            prev_text, prev_truncated = _read_snapshot_text(prev_snap, "db_preview_change")
    new_snap = db.get(Snapshot, change.new_snapshot_id)
    if new_snap and new_snap.workspace_id == workspace_id:
        new_text, _ = _read_snapshot_text(new_snap, "db_preview_change")
    prev_text = _cap_text(prev_text)
    new_text = _cap_text(new_text)

    diff_text: str
    if mode in LIST_DIFF_MODES and prev_text is not None and new_text is not None:
        if prev_truncated:
            diff_text = "(item-level diff skipped: previous text truncated)"
        else:
            ld = diff_lists(
                items_from_normalized(strip_preview_marker(prev_text)),
                items_from_normalized(strip_preview_marker(new_text)),
                mode=mode,
            )
            diff_text = ld.as_text_diff()
    elif prev_text is not None and new_text is not None:
        diff_text = unified_diff(prev_text, new_text)
    elif new_text is not None:
        diff_text = unified_diff("", new_text)
    else:
        diff_text = change.diff_summary or ""

    # Capture plain values before committing the reservation (expires ORM objects).
    monitor_name = monitor.name
    monitor_url = monitor.url
    watch_note = getattr(monitor, "watch_note", None)
    change_category = change.change_category
    ai_summary_text = change.ai_summary
    fallback_diff = diff_text or change.diff_summary or ""

    # Reserve an estimated slot atomically and commit before the slow LLM call
    # so concurrent requests cannot overshoot daily quota or hold locks open.
    try:
        reserved, reserved_counter_id = try_reserve_ai_tokens_for_counter(
            db, workspace, estimated=1000
        )
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    db.commit()

    try:
        text, tokens, model = ask_about_change(
            prompt=body.prompt,
            diff_text=fallback_diff,
            monitor_name=monitor_name,
            url=monitor_url,
            mode=mode,
            watch_note=watch_note,
            change_category=change_category,
            ai_summary=ai_summary_text,
            llm=llm_cfg,
        )
    except Exception as exc:  # noqa: BLE001
        # Refund the speculative reservation only when we failed before getting a reply.
        if reserved:
            try:
                reconcile_ai_tokens(
                    db,
                    workspace_id,
                    reserved=reserved,
                    actual=0,
                    counter_id=reserved_counter_id,
                )
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
        logger.warning(
            "ask_change_failed workspace_id=%s change_id=%s error=%s",
            workspace_id,
            change_id,
            exc,
        )
        raise HTTPException(status_code=502, detail="AI provider request failed") from exc

    if reserved or tokens:
        try:
            reconcile_ai_tokens(
                db,
                workspace_id,
                reserved=reserved,
                actual=tokens,
                counter_id=reserved_counter_id,
            )
            db.commit()
        except Exception:  # noqa: BLE001 - never fail a completed user answer
            db.rollback()
            logger.warning("ask_change_token_reconcile_failed workspace_id=%s", workspace_id)
    return AskChangeOut(text=text, model=model, tokens_used=tokens)


@router.get(
    "/workspaces/{workspace_id}/alerts",
    response_model=list[AlertInboxItem],
)
def list_alerts(
    workspace_id: UUID,
    db: Db,
    _workspace: AnyWs,
    unread_only: bool = Query(default=False),
    include_noise: bool = Query(default=False),
    noise_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[AlertInboxItem]:
    """Workspace-wide change inbox (all monitors)."""
    q = (
        select(ChangeEvent, Monitor)
        .join(Monitor, Monitor.id == ChangeEvent.monitor_id)
        .where(ChangeEvent.workspace_id == workspace_id)
    )
    if unread_only:
        q = q.where(ChangeEvent.is_read.is_(False))
    if noise_only:
        q = q.where(ChangeEvent.is_noise.is_(True))
    elif not include_noise:
        q = q.where(ChangeEvent.is_noise.is_(False))
    q = q.order_by(ChangeEvent.created_at.desc()).limit(limit)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    rows = db.execute(q).all()
    items = [
        AlertInboxItem(
            **ChangeEventOut.model_validate(change).model_dump(),
            monitor_name=monitor.name,
            monitor_url=monitor.url,
            monitor_brand=monitor.brand,
        )
        for change, monitor in rows
    ]
    return items


@router.get(
    "/workspaces/{workspace_id}/alerts/summary",
    response_model=AlertsSummary,
)
def alerts_summary(
    workspace_id: UUID,
    db: Db,
    _workspace: AnyWs,
) -> AlertsSummary:
    # One pass over the workspace's events instead of three separate counts.
    total, unread, noise = db.execute(
        select(
            func.count(),
            func.count().filter(
                ChangeEvent.is_read.is_(False),
                ChangeEvent.is_noise.is_(False),
            ),
            func.count().filter(ChangeEvent.is_noise.is_(True)),
        )
        .select_from(ChangeEvent)
        .where(ChangeEvent.workspace_id == workspace_id)
    ).one()
    return AlertsSummary(total=total or 0, unread=unread or 0, noise=noise or 0)


@router.post(
    "/workspaces/{workspace_id}/changes/{change_id}/noise",
    response_model=ChangeEventOut,
)
def mark_change_noise(
    workspace_id: UUID,
    change_id: UUID,
    body: NoiseFeedbackIn,
    db: Db,
    _workspace: MemberWs,
) -> ChangeEvent:
    change = db.scalar(
        select(ChangeEvent).where(
            ChangeEvent.id == change_id,
            ChangeEvent.workspace_id == workspace_id,
        )
    )
    if change is None:
        raise HTTPException(status_code=404, detail="Change event not found")
    change.is_noise = body.is_noise
    if not body.is_noise and (change.ai_summary or "").startswith("[AI triage]"):
        # A human marked this as a real signal: keep the model's own summary
        # of what changed and drop the stale internal triage reason line. When
        # the triage note had only one line (no detail below it), keep that
        # line minus the marker instead of blanking the summary.
        head, _, rest = (change.ai_summary or "").partition("\n")
        if rest.strip():
            change.ai_summary = rest.strip()
        else:
            change.ai_summary = head.removeprefix("[AI triage]").strip()
    db.commit()
    db.refresh(change)
    return change


@router.post(
    "/workspaces/{workspace_id}/changes/{change_id}/read",
    response_model=ChangeEventOut,
)
def mark_change_read(
    workspace_id: UUID,
    change_id: UUID,
    body: ReadStateIn,
    db: Db,
    _workspace: MemberWs,
) -> ChangeEvent:
    change = db.scalar(
        select(ChangeEvent).where(
            ChangeEvent.id == change_id,
            ChangeEvent.workspace_id == workspace_id,
        )
    )
    if change is None:
        raise HTTPException(status_code=404, detail="Change event not found")
    change.is_read = body.is_read
    db.commit()
    db.refresh(change)
    return change


@router.post(
    "/workspaces/{workspace_id}/alerts/read-all",
    response_model=AlertsSummary,
)
def mark_all_alerts_read(
    workspace_id: UUID,
    db: Db,
    _workspace: MemberWs,
) -> AlertsSummary:
    mark_read = (
        sa_update(ChangeEvent)
        .where(
            ChangeEvent.workspace_id == workspace_id,
            ChangeEvent.is_read.is_(False),
        )
        .values(is_read=True)
    )
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    db.execute(mark_read)
    db.commit()
    return alerts_summary(workspace_id, db, _workspace)


@router.get(
    "/workspaces/{workspace_id}/snapshots/{snapshot_id}",
    response_model=SnapshotAccessOut,
)
def get_snapshot(
    workspace_id: UUID,
    snapshot_id: UUID,
    db: Db,
    _workspace: AnyWs,
) -> SnapshotAccessOut:
    snap = db.scalar(
        select(Snapshot).where(Snapshot.id == snapshot_id, Snapshot.workspace_id == workspace_id)
    )
    if snap is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    raw_url = None
    if snap.raw_object_key:
        try:
            raw_url = presigned_get_url(snap.raw_object_key, expires_in=3600)
        except StorageError:
            raw_url = None

    if not raw_url and snap.raw_object_key:
        if is_screenshot_asset_key(snap.raw_object_key):
            raw_url = sign_screenshot_asset_url(snap.raw_object_key, expires_in=3600)
        elif snap.run_id and snap.content_type and "image" in snap.content_type:
            raw_url = sign_screenshot_asset_url(
                f"screenshots/{snap.monitor_id}/{snap.run_id}.png", expires_in=3600
            )
        else:
            raw_url = f"/api/v1/workspaces/{workspace_id}/snapshots/{snapshot_id}/raw"

    full_text, _ = _read_snapshot_text(snap, "db_preview", strict_inline_bound=True)
    full_text = _cap_text(strip_item_identities(full_text))

    return SnapshotAccessOut(
        id=snap.id,
        run_id=snap.run_id,
        content_hash=snap.content_hash,
        content_type=snap.content_type,
        byte_size=snap.byte_size,
        normalized_text=full_text or "",
        raw_download_url=raw_url,
        created_at=snap.created_at,
    )


@router.get(
    "/workspaces/{workspace_id}/snapshots/{snapshot_id}/raw",
)
def get_snapshot_raw(
    workspace_id: UUID,
    snapshot_id: UUID,
    db: Db,
    _workspace: AnyWs,
) -> Response:
    snap = db.scalar(
        select(Snapshot).where(Snapshot.id == snapshot_id, Snapshot.workspace_id == workspace_id)
    )
    if snap is None or not snap.raw_object_key:
        raise HTTPException(status_code=404, detail="Snapshot raw content not found")
    data = get_bytes(snap.raw_object_key)
    if data is None:
        if snap.run_id and snap.content_type and "image" in snap.content_type:
            data = get_bytes(f"screenshots/{snap.monitor_id}/{snap.run_id}.png")
        if data is None:
            raise HTTPException(status_code=404, detail="Snapshot raw content missing from storage")
    return Response(
        content=data,
        media_type=snap.content_type or "application/octet-stream",
        # The bytes came from an arbitrary monitored site and may be HTML with
        # active content. Never let them run in the app origin: force a
        # download, block MIME sniffing, and sandbox the document.
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="snapshot-{snap.id}"',
            "Content-Security-Policy": "sandbox; default-src 'none'; base-uri 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/workspaces/{workspace_id}/usage")
def get_usage(
    workspace_id: UUID,
    db: Db,
    workspace: AnyWs,
) -> dict:
    return usage_snapshot(db, workspace_id, workspace=workspace)
