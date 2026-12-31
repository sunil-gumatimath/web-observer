"""Phase 6–7 routes: import, API keys, webhooks, plan catalog, audit, export, members."""

from __future__ import annotations

import csv
import io
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.auth import (
    AuthPrincipal,
    get_current_principal,
    require_human_principal,
    require_role,
    require_workspace_member,
)
from app.db import get_db
from app.models import (
    ApiKey,
    AuditLog,
    ChangeEvent,
    Monitor,
    User,
    WebhookDelivery,
    WebhookEndpoint,
    Workspace,
    WorkspaceMember,
)
from app.rate_limit import limiter
from app.security.ssrf import SSRFError, validate_url_for_fetch
from app.services.api_keys import create_api_key, revoke_api_key
from app.services.audit import write_audit
from app.services.bulk_import import MAX_IMPORT_ROWS, import_monitors, parse_csv
from app.services.plans import get_plan, plans_public
from app.services.run_logs import change_ids_for_runs, fetch_run_log_rows
from app.services.webhooks import new_webhook_secret
from app.workers.branding import enqueue_brand_enrichment_for

router = APIRouter(prefix="/api/v1", tags=["enterprise"])
logger = logging.getLogger(__name__)
Db = Annotated[Session, Depends(get_db)]
Principal = Annotated[AuthPrincipal, Depends(get_current_principal)]


class BulkImportBody(BaseModel):
    # Bounded so a single request cannot monopolize the worker pool or the
    # DB with thousands of monitor creations per import.
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=2_000)
    csv_text: str | None = Field(default=None, max_length=3_000_000)


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # Workspace RBAC role this key acts as. Defaults to "viewer" (least
    # privilege); pass "admin" only when the integration genuinely needs write
    # access. "owner" is not grantable via an API key.
    role: str = Field(default="viewer", max_length=32, pattern="^(viewer|member|admin)$")


class ApiKeyOut(BaseModel):
    id: uuid.UUID
    name: str
    key_prefix: str
    role: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None

    model_config = ConfigDict(from_attributes=True)


class ApiKeyCreated(ApiKeyOut):
    raw_key: str


class WebhookCreate(BaseModel):
    # https URLs pass SSRF validation downstream; cap length so header/log
    # injection via absurdly long values stays impossible end to end.
    url: str = Field(min_length=1, max_length=2_048)


class WebhookOut(BaseModel):
    id: uuid.UUID
    url: str
    enabled: bool
    created_at: datetime
    secret: str | None = None

    model_config = ConfigDict(from_attributes=True)


class MemberOut(BaseModel):
    user_id: uuid.UUID
    email: str | None
    role: str


class MemberRoleUpdate(BaseModel):
    role: str


@router.get("/billing/plans")
def list_plans() -> list[dict]:
    return plans_public()


@router.post("/workspaces/{workspace_id}/monitors/import")
@limiter.limit("10/minute")
def bulk_import_monitors(
    request: Request,
    workspace_id: UUID,
    body: BulkImportBody,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("member")),
) -> dict:
    rows = list(body.items)
    if body.csv_text:
        remaining = max(0, MAX_IMPORT_ROWS - len(rows))
        try:
            rows.extend(parse_csv(body.csv_text, max_rows=remaining))
        except (ValueError, csv.Error) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not rows:
        raise HTTPException(status_code=400, detail="No items or csv_text provided")
    if len(rows) > MAX_IMPORT_ROWS:
        raise HTTPException(
            status_code=422,
            detail=f"Bulk import exceeds maximum of {MAX_IMPORT_ROWS} rows",
        )
    result = import_monitors(db, workspace, rows)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitors.import",
        resource_type="monitor",
        meta={"created": len(result.created), "errors": len(result.errors)},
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


def _monitor_export_row(m: Monitor, *, for_csv: bool) -> dict[str, Any]:
    tags_val = getattr(m, "tags", None)
    ignore_sel_val = getattr(m, "ignore_selectors", None)
    ignore_rx_val = getattr(m, "ignore_regexes", None)
    alert_cfg_val = getattr(m, "alert_config", None)
    req_body = getattr(m, "request_body", None)
    return {
        "id": str(m.id),
        "name": m.name,
        "url": m.url,
        "mode": m.mode,
        "css_selector": (m.css_selector or "") if for_csv else m.css_selector,
        "wait_selector": (m.wait_selector or "") if for_csv else m.wait_selector,
        "schedule_interval_minutes": m.schedule_interval_minutes,
        "timezone": getattr(m, "timezone", None) or "UTC",
        "enabled": m.enabled,
        "js_required": m.js_required,
        "screenshots_enabled": bool(getattr(m, "screenshots_enabled", False)),
        "http_method": getattr(m, "http_method", None) or "GET",
        "request_body": (json.dumps(req_body) if req_body is not None else "")
        if for_csv
        else req_body,
        "watch_note": (getattr(m, "watch_note", None) or "")
        if for_csv
        else getattr(m, "watch_note", None),
        "semantic_trigger": (getattr(m, "semantic_trigger", None) or "")
        if for_csv
        else getattr(m, "semantic_trigger", None),
        "tags": (json.dumps(tags_val) if tags_val else "") if for_csv else tags_val,
        "ignore_selectors": (json.dumps(ignore_sel_val) if ignore_sel_val else "")
        if for_csv
        else ignore_sel_val,
        "ignore_regexes": (json.dumps(ignore_rx_val) if ignore_rx_val else "")
        if for_csv
        else ignore_rx_val,
        "alert_config": (json.dumps(alert_cfg_val) if alert_cfg_val else "")
        if for_csv
        else alert_cfg_val,
    }


@router.get("/workspaces/{workspace_id}/export/monitors")
def export_monitors(
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_workspace_member),
    format: str = Query(default="json"),
) -> Response:
    if format not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="format must be 'csv' or 'json'")
    monitors = db.scalars(
        select(Monitor)
        .where(Monitor.workspace_id == workspace_id)
        .order_by(Monitor.created_at)
        .limit(5_000)
    ).all()
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="monitors.exported",
        resource_type="workspace",
        resource_id=str(workspace_id),
        meta={"format": format, "count": len(monitors)},
    )
    db.commit()

    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        headers: list[str] | None = None
        for m in monitors:
            row = _monitor_export_row(m, for_csv=True)
            if headers is None:
                headers = list(row.keys())
                w.writerow(headers)
            w.writerow([_csv_cell(row[h]) for h in headers])
        if headers is None:
            w.writerow(
                [
                    "id",
                    "name",
                    "url",
                    "mode",
                    "css_selector",
                    "wait_selector",
                    "schedule_interval_minutes",
                    "timezone",
                    "enabled",
                    "js_required",
                    "screenshots_enabled",
                    "http_method",
                    "request_body",
                    "watch_note",
                    "semantic_trigger",
                    "tags",
                    "ignore_selectors",
                    "ignore_regexes",
                    "alert_config",
                ]
            )
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="monitors.csv"',
                "X-Content-Type-Options": "nosniff",
            },
        )
    data = [_monitor_export_row(m, for_csv=False) for m in monitors]
    return Response(content=json.dumps(data), media_type="application/json")


@router.get("/workspaces/{workspace_id}/export/changes")
def export_changes(
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_workspace_member),
    limit: int = Query(default=500, ge=1, le=5000),
) -> list[dict]:
    events = db.scalars(
        select(ChangeEvent)
        .where(ChangeEvent.workspace_id == workspace_id)
        .order_by(ChangeEvent.created_at.desc())
        .limit(limit)
    ).all()
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="changes.exported",
        resource_type="workspace",
        resource_id=str(workspace_id),
        meta={"limit": limit, "count": len(events)},
    )
    db.commit()
    return [
        {
            "id": str(e.id),
            "monitor_id": str(e.monitor_id),
            "diff_summary": e.diff_summary,
            "ai_summary": e.ai_summary,
            "category": e.change_category,
            "title": getattr(e, "title", None),
            "impact": getattr(e, "impact", None),
            "confidence": getattr(e, "confidence", None),
            "is_noise": e.is_noise,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in events
    ]


# Cap the in-memory export: a very busy workspace can have hundreds of
# thousands of runs; exporting them all would balloon the response.
MAX_RUNS_EXPORT = 20_000


def _csv_cell(value: object) -> object:
    """Neutralize spreadsheet formula-injection prefixes in CSV string cells."""
    if value is None:
        return ""
    if isinstance(value, str) and value:
        stripped = value.lstrip()
        if value[0] in ("=", "+", "-", "@", "|", "\t", "\r", "\n") or (
            stripped and stripped[0] in ("=", "+", "-", "@", "|")
        ):
            return "'" + value
    return value


@router.get("/workspaces/{workspace_id}/export/runs")
def export_runs(
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_workspace_member),
    format: str = Query(default="csv"),
    monitor_id: UUID | None = Query(default=None),
    outcome: str = Query(default="all"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
) -> Response:
    """Check-history export (CSV/JSON) honouring the same filters as the Logs tab."""
    if format not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="format must be 'csv' or 'json'")
    try:
        rows = fetch_run_log_rows(
            db,
            workspace_id,
            limit=MAX_RUNS_EXPORT,
            monitor_id=monitor_id,
            outcome=outcome,
            date_from=date_from,
            date_to=date_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="runs.exported",
        resource_type="workspace",
        resource_id=str(workspace_id),
        meta={"format": format, "count": len(rows), "outcome": outcome},
    )
    db.commit()

    def _iso(dt: datetime | None) -> str:
        return dt.isoformat() if dt is not None else ""

    def _row_dict(run, monitor, change_id) -> dict:
        return {
            "run_id": str(run.id),
            "monitor_name": monitor.name if monitor is not None else "",
            "monitor_url": monitor.url if monitor is not None else "",
            "status": run.status,
            "http_status": run.http_status,
            "latency_ms": run.latency_ms,
            "changed": bool(change_id),
            "change_id": str(change_id) if change_id else "",
            "error_code": run.error_code,
            "error_message": run.error_message,
            "scheduled_at": _iso(run.scheduled_at),
            "started_at": _iso(run.started_at),
            "finished_at": _iso(run.finished_at),
            "created_at": _iso(run.created_at),
        }

    change_map = change_ids_for_runs(db, workspace_id, [run.id for run, _m in rows])

    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            [
                "run_id",
                "monitor_name",
                "monitor_url",
                "status",
                "http_status",
                "latency_ms",
                "changed",
                "change_id",
                "error_code",
                "error_message",
                "scheduled_at",
                "started_at",
                "finished_at",
                "created_at",
            ]
        )
        for run, monitor in rows:
            d = _row_dict(run, monitor, change_map.get(run.id))
            w.writerow([_csv_cell(v) for v in d.values()])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="runs.csv"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    return Response(
        content=json.dumps(
            [_row_dict(run, monitor, change_map.get(run.id)) for run, monitor in rows]
        ),
        media_type="application/json",
    )


@router.get("/workspaces/{workspace_id}/api-keys", response_model=list[ApiKeyOut])
def list_api_keys(
    workspace_id: UUID,
    db: Db,
    workspace: Workspace = Depends(require_role("admin")),
) -> list[ApiKey]:
    return list(
        db.scalars(
            select(ApiKey)
            .where(ApiKey.workspace_id == workspace_id)
            .order_by(ApiKey.created_at.desc())
        ).all()
    )


@router.post("/workspaces/{workspace_id}/api-keys", response_model=ApiKeyCreated)
def create_key(
    workspace_id: UUID,
    body: ApiKeyCreate,
    response: Response,
    db: Db,
    principal: AuthPrincipal = Depends(require_human_principal),
    workspace: Workspace = Depends(require_role("admin")),
) -> ApiKeyCreated:
    response.headers["Cache-Control"] = "private, no-store"
    plan = get_plan(workspace)
    if not plan.api_keys:
        raise HTTPException(status_code=403, detail=f"Plan {plan.name} does not include API keys")
    # Serialize key issuance with member removal/demotion on the workspace row so
    # a concurrent remove_member cannot commit without revoking this new key.
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    member_user_id = principal.api_key_user_id or principal.user_id
    if member_user_id is not None and not principal.is_internal:
        current_role = db.scalar(
            select(WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == member_user_id,
            )
        )
        if current_role is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        if current_role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
    row, raw = create_api_key(
        db,
        workspace_id=workspace_id,
        name=body.name,
        created_by=principal.user_id,
        role=body.role,
    )
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="api_key.created",
        resource_type="api_key",
        resource_id=str(row.id),
    )
    db.commit()
    db.refresh(row)
    return ApiKeyCreated(**ApiKeyOut.model_validate(row).model_dump(), raw_key=raw)


@router.delete("/workspaces/{workspace_id}/api-keys/{key_id}", status_code=204)
def delete_key(
    workspace_id: UUID,
    key_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> None:
    key = db.scalar(select(ApiKey).where(ApiKey.id == key_id, ApiKey.workspace_id == workspace_id))
    if key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    if key.revoked_at is not None:
        return
    revoke_api_key(db, key)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="api_key.revoked",
        resource_type="api_key",
        resource_id=str(key_id),
    )
    db.commit()


@router.get("/workspaces/{workspace_id}/webhooks", response_model=list[WebhookOut])
def list_webhooks(
    workspace_id: UUID,
    db: Db,
    workspace: Workspace = Depends(require_role("admin")),
) -> list[WebhookOut]:
    rows = db.scalars(
        select(WebhookEndpoint).where(WebhookEndpoint.workspace_id == workspace_id)
    ).all()
    return [
        WebhookOut(id=r.id, url=r.url, enabled=r.enabled, created_at=r.created_at, secret=None)
        for r in rows
    ]


@router.post("/workspaces/{workspace_id}/webhooks", response_model=WebhookOut)
def create_webhook(
    workspace_id: UUID,
    body: WebhookCreate,
    response: Response,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> WebhookOut:
    response.headers["Cache-Control"] = "private, no-store"
    plan = get_plan(workspace)
    if not plan.webhooks:
        raise HTTPException(status_code=403, detail=f"Plan {plan.name} does not include webhooks")
    if not body.url.startswith("https://"):
        raise HTTPException(status_code=400, detail="Webhook URL must be https")
    try:
        validate_url_for_fetch(body.url, resolve_dns=True)
    except SSRFError as exc:
        raise HTTPException(
            status_code=400, detail={"error_code": exc.code, "message": str(exc)}
        ) from exc
    secret = new_webhook_secret()
    row = WebhookEndpoint(workspace_id=workspace_id, url=body.url, secret=secret, enabled=True)
    db.add(row)
    db.flush()
    parsed_url = urlparse(body.url)
    safe_host = parsed_url.netloc.rsplit("@", 1)[-1]
    redacted_url = f"{parsed_url.scheme}://{safe_host}" if safe_host else ""
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="webhook.created",
        resource_type="webhook",
        resource_id=str(row.id),
        meta={"url": redacted_url},
    )
    db.commit()
    db.refresh(row)
    return WebhookOut(
        id=row.id, url=row.url, enabled=row.enabled, created_at=row.created_at, secret=secret
    )


@router.delete("/workspaces/{workspace_id}/webhooks/{endpoint_id}", status_code=204)
def delete_webhook(
    workspace_id: UUID,
    endpoint_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> None:
    row = db.scalar(
        select(WebhookEndpoint).where(
            WebhookEndpoint.id == endpoint_id, WebhookEndpoint.workspace_id == workspace_id
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    db.delete(row)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="webhook.deleted",
        resource_type="webhook",
        resource_id=str(endpoint_id),
    )
    db.commit()


@router.get("/workspaces/{workspace_id}/webhook-deliveries")
def list_webhook_deliveries(
    workspace_id: UUID,
    db: Db,
    workspace: Workspace = Depends(require_role("admin")),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    rows = db.scalars(
        select(WebhookDelivery)
        .where(WebhookDelivery.workspace_id == workspace_id)
        .order_by(WebhookDelivery.created_at.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": str(r.id),
            "endpoint_id": str(r.endpoint_id),
            "event_type": r.event_type,
            "status": r.status,
            "response_code": r.response_code,
            "attempts": r.attempts,
            "last_error": r.last_error,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.post("/workspaces/{workspace_id}/webhook-deliveries/{delivery_id}/retry")
@limiter.limit("10/minute")
def retry_webhook_delivery(
    request: Request,
    workspace_id: UUID,
    delivery_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> dict:
    """Re-enqueue a failed or pending webhook delivery.

    Moves the delivery back to ``pending`` without resetting its ``attempts``
    counter (preserving the 5-attempt automatic retry cap in
    :func:`deliver_webhook`), then dispatches the delivery actor. Succeeded and
    in-flight ``processing`` deliveries are not re-sent.
    """
    delivery = db.scalar(
        select(WebhookDelivery).where(
            WebhookDelivery.id == delivery_id,
            WebhookDelivery.workspace_id == workspace_id,
        )
    )
    if delivery is None:
        raise HTTPException(status_code=404, detail="Webhook delivery not found")
    if delivery.status == "sent":
        return {
            "id": str(delivery.id),
            "status": delivery.status,
            "retried": False,
            "message": "Already sent",
        }
    if delivery.status not in ("failed", "pending"):
        return {
            "id": str(delivery.id),
            "status": delivery.status,
            "retried": False,
            "message": f"Delivery is already {delivery.status}",
        }
    if delivery.attempts >= 5:
        return {
            "id": str(delivery.id),
            "status": delivery.status,
            "retried": False,
            "message": "Maximum delivery attempts (5) reached",
        }
    endpoint = db.scalar(
        select(WebhookEndpoint).where(
            WebhookEndpoint.id == delivery.endpoint_id,
            WebhookEndpoint.workspace_id == workspace_id,
        )
    )
    if endpoint is None or not endpoint.enabled:
        return {
            "id": str(delivery.id),
            "status": delivery.status,
            "retried": False,
            "message": "Webhook endpoint is disabled or missing",
        }
    if delivery.status == "pending":
        updated_at = getattr(delivery, "updated_at", None) or getattr(delivery, "created_at", None)
        if updated_at is not None:
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=UTC)
            if datetime.now(UTC) - updated_at < timedelta(seconds=60):
                return {
                    "id": str(delivery.id),
                    "status": delivery.status,
                    "retried": False,
                    "message": "Delivery was recently queued; wait 60s before retrying",
                }

    claimed = db.execute(
        sa_update(WebhookDelivery)
        .where(
            WebhookDelivery.id == delivery_id,
            WebhookDelivery.workspace_id == workspace_id,
            WebhookDelivery.status.in_(("failed", "pending")),
            WebhookDelivery.attempts < 5,
        )
        .values(status="pending", last_error=None)
    )
    if claimed.rowcount != 1:  # type: ignore[attr-defined]
        db.rollback()
        return {
            "id": str(delivery.id),
            "status": delivery.status,
            "retried": False,
            "message": "Delivery is no longer retryable",
        }
    # write_audit flushes internally so status update and audit commit together.
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="webhook.delivery_retried",
        resource_type="webhook_delivery",
        resource_id=str(delivery.id),
    )
    db.commit()

    from app.workers.webhooks import deliver_webhook_message

    try:
        deliver_webhook_message.send(str(delivery.id))
    except Exception:  # noqa: BLE001 - DB row is already pending; reaper/retry can recover
        logger.warning("webhook_retry_enqueue_failed delivery_id=%s", delivery.id, exc_info=True)
    return {
        "id": str(delivery.id),
        "status": "pending",
        "retried": True,
        "message": "Re-enqueued for delivery",
    }


@router.get("/workspaces/{workspace_id}/audit-logs")
def list_audit_logs(
    workspace_id: UUID,
    db: Db,
    workspace: Workspace = Depends(require_role("admin")),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict]:
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.workspace_id == workspace_id)
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": str(r.id),
            "action": r.action,
            "resource_type": r.resource_type,
            "resource_id": r.resource_id,
            "actor_email": r.actor_email,
            "meta": r.meta,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/workspaces/{workspace_id}/members", response_model=list[MemberOut])
def list_members(
    workspace_id: UUID,
    db: Db,
    workspace: Workspace = Depends(require_workspace_member),
) -> list[MemberOut]:
    rows = db.execute(
        select(WorkspaceMember, User)
        .outerjoin(User, User.id == WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace_id)
    ).all()
    return [
        MemberOut(user_id=m.user_id, email=user.email if user else None, role=m.role)
        for m, user in rows
    ]


def _assert_not_last_owner(db: Db, workspace_id: UUID) -> None:
    """Lock workspace row and verify at least one other owner remains."""
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    owner_count = (
        db.scalar(
            select(func.count())
            .select_from(WorkspaceMember)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.role == "owner",
            )
        )
        or 0
    )
    if owner_count <= 1:
        raise HTTPException(status_code=400, detail="Cannot remove the last owner")


def _get_membership(db: Session, workspace_id: UUID, user_id: UUID) -> WorkspaceMember:
    membership = db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    if membership is None:
        raise HTTPException(status_code=404, detail="Member not found")
    return membership


@router.patch("/workspaces/{workspace_id}/members/{user_id}")
def update_member_role(
    workspace_id: UUID,
    user_id: UUID,
    body: MemberRoleUpdate,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("owner")),
) -> MemberOut:
    if body.role not in ("owner", "admin", "member", "viewer"):
        raise HTTPException(status_code=400, detail="Invalid role")
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    membership = _get_membership(db, workspace_id, user_id)
    if membership.role == "owner" and body.role != "owner":
        _assert_not_last_owner(db, workspace_id)
    membership.role = body.role
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="member.role_updated",
        resource_type="user",
        resource_id=str(user_id),
        meta={"role": body.role},
    )
    db.commit()
    user = db.get(User, user_id)
    return MemberOut(user_id=user_id, email=user.email if user else None, role=body.role)


@router.delete("/workspaces/{workspace_id}/members/{user_id}", status_code=204)
def remove_member(
    workspace_id: UUID,
    user_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("owner")),
) -> None:
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    membership = _get_membership(db, workspace_id, user_id)
    if membership.role == "owner":
        _assert_not_last_owner(db, workspace_id)
    db.delete(membership)
    # Revoke any workspace API keys created by the removed member so they
    # cannot continue calling API endpoints after removal.
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    db.execute(
        sa_update(ApiKey)
        .where(
            ApiKey.workspace_id == workspace_id,
            ApiKey.created_by_user_id == user_id,
            ApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="member.removed",
        resource_type="user",
        resource_id=str(user_id),
    )
    db.commit()
