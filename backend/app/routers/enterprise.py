"""Phase 6–7 routes: import, API keys, webhooks, billing, audit, export, members."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
import time
import uuid
from collections import deque
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import urlparse
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import AuthPrincipal, get_current_principal, require_role, require_workspace_member
from app.config import get_settings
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
from app.services.plans import ACTIVE_PAID_PLAN_STATUSES, PLANS, get_plan, plans_public
from app.services.run_logs import change_ids_for_runs, fetch_run_log_rows
from app.services.webhooks import new_webhook_secret
from app.workers.branding import enqueue_brand_enrichment_for

router = APIRouter(prefix="/api/v1", tags=["enterprise"])
logger = logging.getLogger(__name__)
Db = Annotated[Session, Depends(get_db)]
Principal = Annotated[AuthPrincipal, Depends(get_current_principal)]

_STRIPE_CHECKOUT_URL = "https://api.stripe.com/v1/checkout/sessions"
_STRIPE_BILLING_PORTAL_URL = "https://api.stripe.com/v1/billing_portal/sessions"
_STRIPE_SUBSCRIPTIONS_URL = "https://api.stripe.com/v1/subscriptions"
_STRIPE_WEBHOOK_TOLERANCE_SECONDS = 300
_EXISTING_SUBSCRIPTION_PORTAL_STATUSES = ACTIVE_PAID_PLAN_STATUSES | {"unpaid", "paused"}
_DELETED_SUBSCRIPTION_IDS: deque[str] = deque(maxlen=512)
_DELETED_SUBSCRIPTION_ACTION = "billing.subscription_deleted"
_DELETED_SUBSCRIPTION_RESOURCE = "stripe_subscription"


def _is_deleted_subscription(db: Session, sub_id: str | None) -> bool:
    if not isinstance(sub_id, str) or not sub_id:
        return False
    if sub_id in _DELETED_SUBSCRIPTION_IDS:
        return True
    row = db.scalar(
        select(AuditLog)
        .where(
            AuditLog.action == _DELETED_SUBSCRIPTION_ACTION,
            AuditLog.resource_type == _DELETED_SUBSCRIPTION_RESOURCE,
            AuditLog.resource_id == sub_id[:64],
        )
        .limit(1)
    )
    if (
        isinstance(row, AuditLog)
        and (row.meta or {}).get("subscription_id", row.resource_id) == sub_id
    ):
        _DELETED_SUBSCRIPTION_IDS.append(sub_id)
        return True
    return False


def _record_deleted_subscription(db: Session, workspace_id: UUID, sub_id: str | None) -> bool:
    if not isinstance(sub_id, str) or not sub_id:
        return False
    inserted = False
    if not _is_deleted_subscription(db, sub_id):
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=None,
            action=_DELETED_SUBSCRIPTION_ACTION,
            resource_type=_DELETED_SUBSCRIPTION_RESOURCE,
            resource_id=sub_id[:64],
            meta={"subscription_id": sub_id},
        )
        inserted = True
    if sub_id not in _DELETED_SUBSCRIPTION_IDS:
        _DELETED_SUBSCRIPTION_IDS.append(sub_id)
    return inserted


def _fetch_stripe_subscription_status(sub_id: str, stripe_secret: str) -> str | None:
    try:
        resp = httpx.get(
            f"{_STRIPE_SUBSCRIPTIONS_URL}/{sub_id}",
            headers={"Authorization": f"Bearer {stripe_secret}"},
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        logger.warning("stripe_subscription_lookup_failed sub_id=%s error=%s", sub_id, exc)
        raise HTTPException(status_code=502, detail="Failed to verify Stripe subscription") from exc
    if resp.status_code == 404:
        return "canceled"
    if resp.status_code >= 400:
        logger.warning(
            "stripe_subscription_lookup_error sub_id=%s status=%s", sub_id, resp.status_code
        )
        raise HTTPException(status_code=502, detail="Failed to verify Stripe subscription")
    status_val = resp.json().get("status")
    return status_val.lower() if isinstance(status_val, str) and status_val else None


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


class PlanCheckoutBody(BaseModel):
    plan: str
    success_url: str = "http://localhost:3000/settings?billing=success"
    cancel_url: str = "http://localhost:3000/settings?billing=cancel"


def _allowed_redirect_origins(settings: Any) -> set[str]:
    """Explicit frontend origins allowed for Stripe Checkout redirects."""
    raw = (getattr(settings, "cors_origins", "") or "").strip()
    origins = [o.strip().rstrip("/").lower() for o in re.split(r"[,\s]+", raw) if o.strip()]
    frontend = (getattr(settings, "frontend_url", None) or "").strip().rstrip("/").lower()
    if frontend and frontend not in origins:
        origins.append(frontend)
    if not origins:
        return {"http://localhost:3000", "http://127.0.0.1:3000"}
    return set(origins)


def _validate_checkout_url(url: str, *, field_name: str, allowed_origins: set[str]) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")
    origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    if origin not in allowed_origins:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: origin not allowed")
    return cleaned


def _verify_stripe_signature(
    payload: bytes, sig_header: str | None, secret: str, *, now: int | None = None
) -> None:
    if not sig_header:
        raise HTTPException(status_code=400, detail="Missing Stripe-Signature header")
    timestamp_str: str | None = None
    v1_sigs: list[str] = []
    for item in sig_header.split(","):
        k, sep, v = item.strip().partition("=")
        if not sep:
            continue
        if k == "t":
            timestamp_str = v.strip()
        elif k == "v1":
            v1_sigs.append(v.strip())
    if not timestamp_str or not v1_sigs:
        raise HTTPException(status_code=400, detail="Malformed Stripe-Signature header")
    try:
        timestamp = int(timestamp_str)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Stripe-Signature timestamp") from exc

    current_ts = int(time.time()) if now is None else now
    if abs(current_ts - timestamp) > _STRIPE_WEBHOOK_TOLERANCE_SECONDS:
        raise HTTPException(status_code=400, detail="Stripe webhook timestamp outside tolerance")

    signed_payload = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in v1_sigs):
        raise HTTPException(status_code=400, detail="Invalid Stripe signature")


def _find_workspace_for_stripe_event(db: Session, obj: dict[str, Any]) -> Workspace | None:
    metadata = obj.get("metadata") or {}
    if isinstance(metadata, dict):
        raw_ws_id = metadata.get("workspace_id") or obj.get("client_reference_id")
    else:
        raw_ws_id = obj.get("client_reference_id")
    if raw_ws_id:
        try:
            ws_uuid = UUID(str(raw_ws_id))
        except ValueError:
            ws_uuid = None
        if ws_uuid is not None:
            ws = db.get(Workspace, ws_uuid)
            if ws is not None:
                return ws
    sub_id = obj.get("subscription") or obj.get("id")
    if isinstance(sub_id, str) and sub_id.startswith("sub_"):
        return db.scalar(select(Workspace).where(Workspace.stripe_subscription_id == sub_id))
    return None


@router.get("/billing/plans")
def list_plans() -> list[dict]:
    return plans_public()


@router.post("/workspaces/{workspace_id}/billing/checkout")
def create_checkout(
    workspace_id: UUID,
    body: PlanCheckoutBody,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("owner")),
) -> dict:
    if body.plan not in PLANS or body.plan == "free":
        raise HTTPException(status_code=400, detail="Invalid plan")
    settings = get_settings()
    stripe_secret = (getattr(settings, "stripe_secret_key", None) or "").strip()
    if not stripe_secret:
        # Simulated upgrade for local/dev only (solo users skip real billing).
        if not settings.is_development:
            raise HTTPException(status_code=501, detail="Stripe is not configured")
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=principal,
            action="billing.checkout_started",
            resource_type="workspace",
            resource_id=str(workspace_id),
            meta={"plan": body.plan, "mode": "simulated"},
        )
        workspace.plan = body.plan
        workspace.plan_status = "active"
        db.commit()
        return {
            "mode": "simulated",
            "message": f"Plan set to {body.plan} (no STRIPE_SECRET_KEY configured)",
            "checkout_url": body.success_url,
        }

    webhook_secret = (getattr(settings, "stripe_webhook_secret", None) or "").strip()
    if not webhook_secret:
        raise HTTPException(
            status_code=501,
            detail="Stripe webhook secret is not configured",
        )

    allowed_origins = _allowed_redirect_origins(settings)
    success_url = _validate_checkout_url(
        body.success_url, field_name="success_url", allowed_origins=allowed_origins
    )
    cancel_url = _validate_checkout_url(
        body.cancel_url, field_name="cancel_url", allowed_origins=allowed_origins
    )

    existing_sub = getattr(workspace, "stripe_subscription_id", None)
    existing_status = (getattr(workspace, "plan_status", None) or "active").lower()
    if existing_sub and existing_status in _EXISTING_SUBSCRIPTION_PORTAL_STATUSES:
        if not workspace.stripe_customer_id:
            raise HTTPException(
                status_code=409,
                detail="Workspace already has an active subscription",
            )
        try:
            portal_resp = httpx.post(
                _STRIPE_BILLING_PORTAL_URL,
                data={
                    "customer": workspace.stripe_customer_id,
                    "return_url": success_url,
                },
                headers={"Authorization": f"Bearer {stripe_secret}"},
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "stripe_portal_request_failed workspace_id=%s error=%s", workspace_id, exc
            )
            raise HTTPException(status_code=502, detail="Failed to reach Stripe") from exc
        if portal_resp.status_code >= 400:
            logger.warning(
                "stripe_portal_error workspace_id=%s status=%s",
                workspace_id,
                portal_resp.status_code,
            )
            raise HTTPException(
                status_code=502, detail="Stripe billing portal session creation failed"
            )
        portal_data = portal_resp.json()
        portal_url = portal_data.get("url")
        portal_id = portal_data.get("id")
        if not portal_url or not portal_id:
            raise HTTPException(status_code=502, detail="Invalid response from Stripe")
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=principal,
            action="billing.portal_opened",
            resource_type="workspace",
            resource_id=str(workspace_id),
            meta={"plan": body.plan, "mode": "portal", "session_id": portal_id},
        )
        db.commit()
        return {
            "mode": "portal",
            "session_id": portal_id,
            "checkout_url": portal_url,
        }

    plan_limits = PLANS[body.plan]
    price_id = (getattr(settings, f"stripe_price_{body.plan}", None) or "").strip() or None
    if not price_id and plan_limits.price_monthly_usd <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"Plan {body.plan} requires a configured Stripe price ID",
        )

    form_data: dict[str, str] = {
        "mode": "subscription",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": str(workspace_id),
        "metadata[workspace_id]": str(workspace_id),
        "metadata[plan]": body.plan,
        "subscription_data[metadata][workspace_id]": str(workspace_id),
        "subscription_data[metadata][plan]": body.plan,
        "line_items[0][quantity]": "1",
    }
    if price_id:
        form_data["line_items[0][price]"] = price_id
    else:
        form_data["line_items[0][price_data][currency]"] = "usd"
        form_data["line_items[0][price_data][unit_amount]"] = str(
            plan_limits.price_monthly_usd * 100
        )
        form_data["line_items[0][price_data][recurring][interval]"] = "month"
        form_data["line_items[0][price_data][product_data][name]"] = (
            f"Web Observer {plan_limits.name.title()} Plan"
        )

    if workspace.stripe_customer_id:
        form_data["customer"] = workspace.stripe_customer_id
    elif (
        principal.email
        and "@" in principal.email
        and not principal.email.endswith(".local")
        and not principal.email.startswith("apikey@")
    ):
        form_data["customer_email"] = principal.email

    try:
        resp = httpx.post(
            _STRIPE_CHECKOUT_URL,
            data=form_data,
            headers={"Authorization": f"Bearer {stripe_secret}"},
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        logger.warning("stripe_checkout_request_failed workspace_id=%s error=%s", workspace_id, exc)
        raise HTTPException(status_code=502, detail="Failed to reach Stripe") from exc

    if resp.status_code >= 400:
        logger.warning(
            "stripe_checkout_error workspace_id=%s status=%s", workspace_id, resp.status_code
        )
        raise HTTPException(status_code=502, detail="Stripe checkout session creation failed")

    session_data = resp.json()
    checkout_url = session_data.get("url")
    session_id = session_data.get("id")
    if not checkout_url or not session_id:
        raise HTTPException(status_code=502, detail="Invalid response from Stripe")

    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="billing.checkout_started",
        resource_type="workspace",
        resource_id=str(workspace_id),
        meta={"plan": body.plan, "mode": "stripe", "session_id": session_id},
    )
    db.commit()
    return {
        "mode": "stripe",
        "session_id": session_id,
        "checkout_url": checkout_url,
    }


@router.post("/billing/webhook")
async def stripe_webhook(
    request: Request,
    db: Db,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
) -> dict:
    settings = get_settings()
    webhook_secret = (getattr(settings, "stripe_webhook_secret", None) or "").strip()
    if not webhook_secret:
        raise HTTPException(status_code=501, detail="Stripe webhook is not configured")

    raw_body = await request.body()
    _verify_stripe_signature(raw_body, stripe_signature, webhook_secret)

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    event_type = event.get("type")
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(obj, dict):
        raise HTTPException(status_code=400, detail="Invalid Stripe event payload")

    ws = _find_workspace_for_stripe_event(db, obj)
    if ws is not None:
        stripe_secret = (getattr(settings, "stripe_secret_key", None) or "").strip()
        metadata = obj.get("metadata") or {}
        plan = metadata.get("plan") if isinstance(metadata, dict) else None
        if event_type == "checkout.session.completed":
            raw_sub = obj.get("subscription")
            sub_id = raw_sub if isinstance(raw_sub, str) and raw_sub.startswith("sub_") else None
            existing_sub = getattr(ws, "stripe_subscription_id", None)
            existing_status = (getattr(ws, "plan_status", None) or "active").lower()
            if (
                existing_sub
                and sub_id
                and existing_sub != sub_id
                and existing_status != "incomplete"
            ):
                return {"received": True}
            if _is_deleted_subscription(db, sub_id):
                return {"received": True}
            effective_status = "active"
            if stripe_secret and sub_id:
                current_status = await run_in_threadpool(
                    _fetch_stripe_subscription_status, sub_id, stripe_secret
                )
                if current_status not in ACTIVE_PAID_PLAN_STATUSES:
                    return {"received": True}
                effective_status = current_status
            elif not stripe_secret and obj.get("payment_status") == "unpaid":
                return {"received": True}
            if isinstance(plan, str) and plan in PLANS and plan != "free":
                ws.plan = plan
            ws.plan_status = effective_status
            if isinstance(obj.get("customer"), str) and obj["customer"]:
                ws.stripe_customer_id = obj["customer"]
            if sub_id:
                ws.stripe_subscription_id = sub_id
            db.commit()
        elif event_type == "customer.subscription.updated":
            raw_sub = obj.get("id")
            sub_id = raw_sub if isinstance(raw_sub, str) and raw_sub.startswith("sub_") else None
            status_val = obj.get("status")
            normalized_status = (
                status_val[:32].lower() if isinstance(status_val, str) and status_val else None
            )
            recorded_deleted = False
            if normalized_status in ("canceled", "incomplete_expired"):
                recorded_deleted = _record_deleted_subscription(db, ws.id, sub_id)
            existing_sub = getattr(ws, "stripe_subscription_id", None)
            existing_status = (getattr(ws, "plan_status", None) or "active").lower()
            if (
                existing_sub
                and sub_id
                and existing_sub != sub_id
                and existing_status != "incomplete"
            ):
                if recorded_deleted:
                    db.commit()
                return {"received": True}
            if not existing_sub and _is_deleted_subscription(db, sub_id):
                if recorded_deleted:
                    db.commit()
                return {"received": True}
            if (
                not existing_sub
                and ws.plan_status in ("canceled", "incomplete_expired")
                and sub_id
                and stripe_secret
            ):
                current_status = await run_in_threadpool(
                    _fetch_stripe_subscription_status, sub_id, stripe_secret
                )
                if current_status not in ACTIVE_PAID_PLAN_STATUSES:
                    return {"received": True}
                normalized_status = current_status
            if normalized_status in ("canceled", "incomplete_expired"):
                ws.plan = "free"
                ws.plan_status = normalized_status
                ws.stripe_subscription_id = None
            else:
                if (
                    isinstance(plan, str)
                    and plan in PLANS
                    and plan != "free"
                    and (
                        normalized_status is None or normalized_status in ACTIVE_PAID_PLAN_STATUSES
                    )
                ):
                    ws.plan = plan
                if normalized_status:
                    ws.plan_status = normalized_status
                if sub_id:
                    ws.stripe_subscription_id = sub_id
            db.commit()
        elif event_type == "customer.subscription.deleted":
            raw_sub = obj.get("id")
            sub_id = raw_sub if isinstance(raw_sub, str) and raw_sub else None
            recorded_deleted = _record_deleted_subscription(db, ws.id, sub_id)
            if ws.stripe_subscription_id and sub_id and sub_id != ws.stripe_subscription_id:
                if recorded_deleted:
                    db.commit()
                return {"received": True}
            ws.plan = "free"
            ws.plan_status = "canceled"
            ws.stripe_subscription_id = None
            db.commit()

    return {"received": True}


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
        except ValueError as exc:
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


@router.get("/workspaces/{workspace_id}/export/monitors")
def export_monitors(
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_workspace_member),
    format: str = Query(default="json"),
) -> Response:
    monitors = db.scalars(
        select(Monitor).where(Monitor.workspace_id == workspace_id).order_by(Monitor.created_at)
    ).all()
    # Data export is an accountability-relevant read: record who exported.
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
    import json

    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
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
        for m in monitors:
            tags_val = getattr(m, "tags", None)
            ignore_sel_val = getattr(m, "ignore_selectors", None)
            ignore_rx_val = getattr(m, "ignore_regexes", None)
            alert_cfg_val = getattr(m, "alert_config", None)
            w.writerow(
                [
                    _csv_cell(m.id),
                    _csv_cell(m.name),
                    _csv_cell(m.url),
                    _csv_cell(m.mode),
                    _csv_cell(m.css_selector or ""),
                    _csv_cell(m.wait_selector or ""),
                    _csv_cell(m.schedule_interval_minutes),
                    _csv_cell(getattr(m, "timezone", None) or "UTC"),
                    _csv_cell(m.enabled),
                    _csv_cell(m.js_required),
                    _csv_cell(bool(getattr(m, "screenshots_enabled", False))),
                    _csv_cell(getattr(m, "http_method", None) or "GET"),
                    _csv_cell(
                        json.dumps(m.request_body)
                        if getattr(m, "request_body", None) is not None
                        else ""
                    ),
                    _csv_cell(getattr(m, "watch_note", None) or ""),
                    _csv_cell(getattr(m, "semantic_trigger", None) or ""),
                    _csv_cell(json.dumps(tags_val) if tags_val else ""),
                    _csv_cell(json.dumps(ignore_sel_val) if ignore_sel_val else ""),
                    _csv_cell(json.dumps(ignore_rx_val) if ignore_rx_val else ""),
                    _csv_cell(json.dumps(alert_cfg_val) if alert_cfg_val else ""),
                ]
            )
        return Response(content=buf.getvalue(), media_type="text/csv")
    data = [
        {
            "id": str(m.id),
            "name": m.name,
            "url": m.url,
            "mode": m.mode,
            "css_selector": m.css_selector,
            "wait_selector": m.wait_selector,
            "schedule_interval_minutes": m.schedule_interval_minutes,
            "timezone": getattr(m, "timezone", None) or "UTC",
            "enabled": m.enabled,
            "js_required": m.js_required,
            "screenshots_enabled": bool(getattr(m, "screenshots_enabled", False)),
            "http_method": getattr(m, "http_method", None) or "GET",
            "request_body": getattr(m, "request_body", None),
            "watch_note": getattr(m, "watch_note", None),
            "semantic_trigger": getattr(m, "semantic_trigger", None),
            "tags": getattr(m, "tags", None),
            "ignore_selectors": getattr(m, "ignore_selectors", None),
            "ignore_regexes": getattr(m, "ignore_regexes", None),
            "alert_config": getattr(m, "alert_config", None),
        }
        for m in monitors
    ]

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
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r", "\n"):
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
        return Response(content=buf.getvalue(), media_type="text/csv")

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
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> ApiKeyCreated:
    plan = get_plan(workspace)
    if not plan.api_keys:
        raise HTTPException(status_code=403, detail=f"Plan {plan.name} does not include API keys")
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
    return ApiKeyCreated(
        id=row.id,
        name=row.name,
        key_prefix=row.key_prefix,
        role=row.role,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
        raw_key=raw,
    )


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
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> WebhookOut:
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
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="webhook.created",
        resource_type="webhook",
        resource_id=None,
        meta={"url": body.url},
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
def retry_webhook_delivery(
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

    from sqlalchemy import update as sa_update

    claimed = db.execute(
        sa_update(WebhookDelivery)
        .where(
            WebhookDelivery.id == delivery_id,
            WebhookDelivery.workspace_id == workspace_id,
            WebhookDelivery.status.in_(("failed", "pending")),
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
    db.commit()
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
        logging.getLogger(__name__).warning(
            "webhook_retry_enqueue_failed delivery_id=%s", delivery.id, exc_info=True
        )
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
    membership = db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    if membership is None:
        raise HTTPException(status_code=404, detail="Member not found")
    if membership.role == "owner" and body.role != "owner":
        # Lock the workspace row so concurrent owner demotions serialize.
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
    membership = db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    if membership is None:
        raise HTTPException(status_code=404, detail="Member not found")
    if membership.role == "owner":
        # Lock the workspace row so concurrent owner removals serialize.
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
    db.delete(membership)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="member.removed",
        resource_type="user",
        resource_id=str(user_id),
    )
    db.commit()
