from __future__ import annotations

import logging
from typing import Annotated
from urllib.parse import urlparse
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import (
    ROLE_RANK,
    AuthPrincipal,
    get_current_principal,
    require_role,
    require_workspace_member,
)
from app.db import get_db
from app.models import (
    NotificationChannel,
    Workspace,
)
from app.rate_limit import limiter
from app.schemas import (
    NotificationChannelCreate,
    NotificationChannelOut,
    NotificationChannelUpdate,
    validate_email_address,
)
from app.security.ssrf import SSRFError, validate_url_for_fetch
from app.services.audit import write_audit

logger = logging.getLogger(__name__)

Principal = Annotated[AuthPrincipal, Depends(get_current_principal)]
Db = Annotated[Session, Depends(get_db)]
AdminWs = Annotated[Workspace, Depends(require_role("admin"))]
AnyWs = Annotated[Workspace, Depends(require_workspace_member)]

router = APIRouter(prefix="/api/v1", tags=["notifications"])


def _mask_channel_address(channel_type: str, address: str) -> str:
    """Redact notification addresses for non-admin workspace viewers."""
    if (channel_type or "").lower() == "email":
        if "@" not in address:
            return "••••"
        local, domain = address.rsplit("@", 1)
        return f"{local[:1]}••••@{domain}" if local else f"••••@{domain}"
    if (channel_type or "").lower() not in ("slack", "discord"):
        # Unknown/legacy types default-deny instead of echoing the raw address.
        return "••••"
    try:
        parsed = urlparse(address)
        host = parsed.netloc
        scheme = parsed.scheme or "https"
        if host:
            return f"{scheme}://{host}/••••"
    except ValueError:
        pass
    return "••••"


@router.get(
    "/workspaces/{workspace_id}/notification-channels",
    response_model=list[NotificationChannelOut],
)
def list_notification_channels(
    workspace_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: AnyWs,
) -> list[NotificationChannelOut]:
    rows = list(
        db.scalars(
            select(NotificationChannel)
            .where(NotificationChannel.workspace_id == workspace_id)
            .order_by(NotificationChannel.created_at)
        ).all()
    )
    is_admin = ROLE_RANK.get(principal.role_hint or "viewer", 0) >= ROLE_RANK["admin"]
    return [
        NotificationChannelOut(
            id=row.id,
            workspace_id=row.workspace_id,
            type=row.type,
            address=row.address if is_admin else _mask_channel_address(row.type, row.address),
            enabled=row.enabled,
            created_at=row.created_at,
        )
        for row in rows
    ]


def _get_channel(db: Session, workspace_id: UUID, channel_id: UUID) -> NotificationChannel:
    channel = db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.id == channel_id,
            NotificationChannel.workspace_id == workspace_id,
        )
    )
    if channel is None:
        raise HTTPException(status_code=404, detail="Notification channel not found")
    return channel


def _validate_channel_address(channel_type: str, address: str) -> None:
    normalized = channel_type.lower()
    if normalized == "email":
        try:
            validate_email_address(address)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="valid email address required") from exc
        return
    if normalized not in ("slack", "discord"):
        raise HTTPException(status_code=422, detail="Unsupported notification channel type")
    if not address.startswith("https://"):
        raise HTTPException(status_code=400, detail="Webhook address must be an https URL")
    try:
        validate_url_for_fetch(address, resolve_dns=True)
    except SSRFError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error_code": exc.code, "message": str(exc)},
        ) from exc


@router.post(
    "/workspaces/{workspace_id}/notification-channels",
    response_model=NotificationChannelOut,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("10/minute")
def create_notification_channel(
    request: Request,
    workspace_id: UUID,
    body: NotificationChannelCreate,
    db: Db,
    principal: Principal,
    _workspace: AdminWs,
) -> NotificationChannel:
    _validate_channel_address(body.type, str(body.address))
    existing = db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.workspace_id == workspace_id,
            NotificationChannel.type == body.type,
            NotificationChannel.address == str(body.address),
        )
    )
    if existing is not None:
        existing.enabled = body.enabled
        channel = existing
        audit_action = "notification_channel.updated"
        audit_id: str | None = str(existing.id)
        audit_meta = {"type": body.type, "enabled": body.enabled}
    else:
        channel = NotificationChannel(
            workspace_id=workspace_id,
            type=body.type,
            address=str(body.address),
            enabled=body.enabled,
        )
        db.add(channel)
        db.flush()
        audit_action = "notification_channel.created"
        audit_id = str(channel.id)
        audit_meta = {"type": body.type}

    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action=audit_action,
        resource_type="notification_channel",
        resource_id=audit_id,
        meta=audit_meta,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(NotificationChannel).where(
                NotificationChannel.workspace_id == workspace_id,
                NotificationChannel.type == body.type,
                NotificationChannel.address == str(body.address),
            )
        )
        if existing is None:
            raise
        existing.enabled = body.enabled
        channel = existing
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=principal,
            action="notification_channel.updated",
            resource_type="notification_channel",
            resource_id=str(existing.id),
            meta={"type": body.type, "enabled": body.enabled},
        )
        db.commit()
    db.refresh(channel)
    return channel


@router.patch(
    "/workspaces/{workspace_id}/notification-channels/{channel_id}",
    response_model=NotificationChannelOut,
)
def update_notification_channel(
    workspace_id: UUID,
    channel_id: UUID,
    body: NotificationChannelUpdate,
    db: Db,
    principal: Principal,
    _workspace: AdminWs,
) -> NotificationChannel:
    channel = _get_channel(db, workspace_id, channel_id)

    data = body.model_dump(exclude_unset=True)
    channel_type = (channel.type or "email").lower()
    if "address" in data and data["address"] is not None:
        new_address = str(data["address"])
        _validate_channel_address(channel_type, new_address)
        duplicate = db.scalar(
            select(NotificationChannel.id).where(
                NotificationChannel.workspace_id == workspace_id,
                NotificationChannel.type == channel.type,
                NotificationChannel.address == new_address,
                NotificationChannel.id != channel_id,
            )
        )
        if duplicate is not None:
            raise HTTPException(
                status_code=409,
                detail="Notification channel with this address already exists",
            )
        channel.address = new_address
    if "enabled" in data and data["enabled"] is not None:
        channel.enabled = data["enabled"]
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="notification_channel.updated",
        resource_type="notification_channel",
        resource_id=str(channel_id),
        meta={"type": channel_type, "fields": sorted(data.keys())},
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Notification channel with this address already exists",
        ) from exc
    db.refresh(channel)
    return channel


@router.delete(
    "/workspaces/{workspace_id}/notification-channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_notification_channel(
    workspace_id: UUID,
    channel_id: UUID,
    db: Db,
    principal: Principal,
    _workspace: AdminWs,
) -> None:
    channel = _get_channel(db, workspace_id, channel_id)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="notification_channel.deleted",
        resource_type="notification_channel",
        resource_id=str(channel_id),
        meta={"type": (channel.type or "email").lower()},
    )
    db.delete(channel)
    db.commit()


@router.post("/workspaces/{workspace_id}/notification-channels/{channel_id}/test")
@limiter.limit("5/minute")
def test_notification_channel(
    request: Request,
    workspace_id: UUID,
    channel_id: UUID,
    db: Db,
    _workspace: AdminWs,
    principal: AuthPrincipal = Depends(get_current_principal),
) -> dict:
    """Send a one-off test message to verify a channel works.

    Reuses the same delivery helpers as the notification worker so the test
    path matches real delivery. Returns ok/detail rather than raising on a
    delivery failure, so the UI can show the exact error.
    """
    from app.services.crypto import decrypt_secret
    from app.services.email import send_email
    from app.services.usage import (
        QuotaExceeded,
        assert_can_use_notifications,
        increment_notifications,
    )
    from app.workers.notifications import _send_discord, _send_slack

    try:
        assert_can_use_notifications(db, _workspace)
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    channel = _get_channel(db, workspace_id, channel_id)
    actor = principal if isinstance(principal, AuthPrincipal) else None

    title = "[Web Observer] Test notification"
    body = (
        "This is a test message from Web Observer. "
        "If you can read this, your channel is configured correctly."
    )

    ctype = (channel.type or "").lower()
    masked_target = _mask_channel_address(ctype, channel.address)
    error_result: dict | None = None
    try:
        if ctype == "slack":
            _send_slack(channel.address, title, body)
        elif ctype == "discord":
            _send_discord(channel.address, title, body)
        elif ctype == "email":
            raw_ws_key = getattr(_workspace, "resend_api_key", None)
            ws_api_key: str | None = None
            ws_from: str | None = None
            if raw_ws_key:
                ws_api_key = decrypt_secret(raw_ws_key)
                if ws_api_key is None:
                    error_result = {
                        "ok": False,
                        "detail": "Stored Resend API key could not be decrypted",
                    }
                else:
                    ws_from = getattr(_workspace, "email_from", None)
            if error_result is None:
                send_email(
                    to=channel.address,
                    subject=title,
                    text=body,
                    api_key=ws_api_key,
                    from_addr_override=ws_from,
                )
        else:
            error_result = {"ok": False, "detail": "Unsupported notification channel type"}
    except (SSRFError, ValueError) as exc:
        logger.warning("notification_test_rejected channel_id=%s error=%s", channel_id, exc)
        error_result = {
            "ok": False,
            "detail": "Invalid or blocked notification channel destination",
        }
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "notification_test_http_error channel_id=%s status=%s",
            channel_id,
            exc.response.status_code,
        )
        error_result = {
            "ok": False,
            "detail": f"Upstream webhook returned HTTP {exc.response.status_code}",
        }
    except httpx.TimeoutException:
        logger.warning("notification_test_timeout channel_id=%s", channel_id)
        error_result = {"ok": False, "detail": "Notification delivery timed out"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("notification_test_failed channel_id=%s exc=%r", channel_id, exc)
        error_result = {
            "ok": False,
            "detail": f"Notification delivery failed ({type(exc).__name__})",
        }

    try:
        write_audit(
            db,
            workspace_id=workspace_id,
            principal=actor,
            action="notification_channel.tested",
            resource_type="notification_channel",
            resource_id=str(channel_id),
            meta={"type": ctype, "target": masked_target, "ok": error_result is None},
        )
        if error_result is None:
            increment_notifications(db, workspace_id)
        db.commit()
    except Exception:  # noqa: BLE001 - message already sent; don't report delivery failure
        db.rollback()

    if error_result is not None:
        return error_result
    return {"ok": True, "detail": f"Test {ctype} message sent to {channel.address}"}
