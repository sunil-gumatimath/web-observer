"""Signed outbound webhooks for change events."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from dramatiq.errors import Retry
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.models import WebhookDelivery, WebhookEndpoint
from app.security.ssrf import SSRFError, pinned_post, validate_url_for_fetch
from app.services.crypto import decrypt_secret, is_encrypted

logger = logging.getLogger(__name__)


def new_webhook_secret() -> str:
    return secrets.token_urlsafe(32)


def sign_payload(secret: str, body: bytes, timestamp: str) -> str:
    msg = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def enqueue_change_webhooks(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    idempotency_base: str,
) -> list[uuid.UUID]:
    endpoints = db.scalars(
        select(WebhookEndpoint).where(
            WebhookEndpoint.workspace_id == workspace_id,
            WebhookEndpoint.enabled.is_(True),
        )
    ).all()
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    dialect_name = getattr(getattr(db.get_bind(), "dialect", None), "name", None)
    dialect_insert = sqlite_insert if dialect_name == "sqlite" else pg_insert

    ids: list[uuid.UUID] = []
    for ep in endpoints:
        idem = f"{idempotency_base}:endpoint:{ep.id}"
        stmt = (
            dialect_insert(WebhookDelivery)
            .values(
                id=uuid.uuid4(),
                endpoint_id=ep.id,
                workspace_id=workspace_id,
                event_type=event_type,
                payload=payload,
                status="pending",
                attempts=0,
                idempotency_key=idem,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(WebhookDelivery.id)
        )
        with db.begin_nested():
            inserted_id = db.execute(stmt).scalar_one_or_none()
        if inserted_id is not None:
            ids.append(inserted_id)
    return ids


def _backoff_seconds(attempt: int) -> int:
    # Exponential backoff: 30s, 2m, 8m, 30m capped
    return min(30 * (4 ** max(attempt - 1, 0)), 1800)


# 4xx responses other than these mean the receiver understood and refused the
# request (404/410 gone, 401/403 auth, 400/422 bad payload). Retrying an
# identical body is pointless, so they fail the delivery immediately.
_RETRYABLE_CLIENT_ERRORS = frozenset({408, 425, 429})


def _is_retryable_status(status_code: int) -> bool:
    if 400 <= status_code < 500:
        return status_code in _RETRYABLE_CLIENT_ERRORS
    return True


_RETRY_STUCK_SECONDS = 3900  # > max 3600s Retry-After cap; rescues lost Redis retries
_QUERY_URL_RE = re.compile(r"(https?://[^/\s?#]+[^\s?#]*)\?[^\s#]*")


def _redact_url_queries(text: str) -> str:
    """Strip query strings from URLs before storing them in last_error."""
    return _QUERY_URL_RE.sub(r"\1?[redacted]", text)


def reap_stuck_webhook_deliveries(db: Session, older_than_seconds: int = 600) -> int:
    """Reset deliveries stuck in processing or stranded pending with no enqueue.

    The exception paths of :func:`deliver_webhook` always transition the row
    back to PENDING (and raise to dramatiq, which schedules a retry), so a row
    stuck in ``processing`` means its worker died hard mid-delivery — nothing
    else exists to deliver it. A row still in ``pending`` with ``attempts == 0``
    past the threshold means the initial broker enqueue failed or was lost; a
    ``pending`` row with ``attempts > 0`` stale beyond the max backoff window
    means its delayed retry timer was lost. Attempt-capped rows become terminal
    ``failed`` instead.

    Returns the number of rows recovered (re-enqueued or marked failed).
    """
    from datetime import timedelta

    from sqlalchemy import and_, func, or_

    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=older_than_seconds)
    retry_cutoff = now - timedelta(seconds=max(older_than_seconds, _RETRY_STUCK_SECONDS))
    updated_expr = func.coalesce(WebhookDelivery.updated_at, WebhookDelivery.created_at)
    query = (
        select(WebhookDelivery)
        .where(
            or_(
                and_(WebhookDelivery.status == "processing", updated_expr < cutoff),
                and_(
                    WebhookDelivery.status == "pending",
                    WebhookDelivery.attempts == 0,
                    updated_expr < cutoff,
                ),
                and_(
                    WebhookDelivery.status == "pending",
                    WebhookDelivery.attempts > 0,
                    updated_expr < retry_cutoff,
                ),
            )
        )
        .limit(100)
    )
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    stuck = db.scalars(query).all()
    reenqueued: list[uuid.UUID] = []
    pending_ids: set[uuid.UUID] = set()
    state_dirty = False
    for d in stuck:
        prev_status = d.status
        prev_attempts = d.attempts
        if prev_attempts >= 5:
            err = d.last_error or f"retries exhausted ({prev_attempts} attempts)"
            res = db.execute(
                sa_update(WebhookDelivery)
                .where(
                    WebhookDelivery.id == d.id,
                    WebhookDelivery.status == prev_status,
                    WebhookDelivery.attempts == prev_attempts,
                )
                .values(status="failed", last_error=err, updated_at=now)
            )
            if getattr(res, "rowcount", 0) == 1:
                state_dirty = True
                logger.warning(
                    "webhook_delivery_attempts_exhausted id=%s attempts=%d",
                    d.id,
                    prev_attempts,
                )
            continue
        if prev_status != "pending":
            res = db.execute(
                sa_update(WebhookDelivery)
                .where(
                    WebhookDelivery.id == d.id,
                    WebhookDelivery.status == prev_status,
                    WebhookDelivery.attempts == prev_attempts,
                )
                .values(status="pending", updated_at=now)
            )
            if getattr(res, "rowcount", 0) != 1:
                continue
            state_dirty = True
        else:
            pending_ids.add(d.id)
        reenqueued.append(d.id)
    if stuck:
        if state_dirty:
            db.commit()
        from app.workers.webhooks import deliver_webhook_message

        sent_pending_ids: list[uuid.UUID] = []
        sent_count = 0
        for delivery_id in reenqueued:
            try:
                deliver_webhook_message.send(str(delivery_id))
                sent_count += 1
                if delivery_id in pending_ids:
                    sent_pending_ids.append(delivery_id)
            except Exception:  # noqa: BLE001
                logger.exception("webhook_reap_enqueue_failed id=%s", delivery_id)
        if sent_pending_ids:
            # Refresh cooldown only for pending rows whose recovery enqueue succeeded,
            # fenced so we do not touch rows already claimed by a worker.
            db.execute(
                sa_update(WebhookDelivery)
                .where(
                    WebhookDelivery.id.in_(sent_pending_ids),
                    WebhookDelivery.status == "pending",
                )
                .values(updated_at=datetime.now(UTC))
            )
            db.commit()
        logger.info("webhook_reaped_stuck count=%d reenqueued=%d", len(stuck), sent_count)
    return len(stuck)


def deliver_webhook(db: Session, delivery_id: uuid.UUID) -> None:
    delivery = db.get(WebhookDelivery, delivery_id)
    if delivery is None or delivery.status in ("sent", "failed", "processing"):
        return
    endpoint = db.get(WebhookEndpoint, delivery.endpoint_id)
    if endpoint is None or not endpoint.enabled:
        db.execute(
            sa_update(WebhookDelivery)
            .where(
                WebhookDelivery.id == delivery.id,
                WebhookDelivery.status == "pending",
            )
            .values(
                status="failed",
                last_error="endpoint missing/disabled",
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()
        return

    # Claim the row atomically: only a PENDING delivery may transition to
    # PROCESSING. Dramatiq is at-least-once and the reaper re-enqueues rows,
    # so a redelivered message racing a live attempt sees rowcount 0 and
    # exits instead of double-delivering.
    claim_stmt = (
        sa_update(WebhookDelivery)
        .where(
            WebhookDelivery.id == delivery.id,
            WebhookDelivery.status == "pending",
            WebhookDelivery.attempts < 5,
        )
        .values(
            status="processing",
            attempts=WebhookDelivery.attempts + 1,
            updated_at=datetime.now(UTC),
        )
        .returning(WebhookDelivery.attempts)
    )
    claimed_row = db.execute(claim_stmt).first()
    db.commit()
    if claimed_row is None:
        return
    claimed_attempts = int(claimed_row[0])
    # Reload claimed fields (ORM copy is stale after the bulk UPDATE).
    db.refresh(delivery)

    def _finish_delivery(**values: object) -> bool:
        res = db.execute(
            sa_update(WebhookDelivery)
            .where(
                WebhookDelivery.id == delivery.id,
                WebhookDelivery.status == "processing",
                WebhookDelivery.attempts == claimed_attempts,
            )
            .values(updated_at=datetime.now(UTC), **values)
        )
        db.commit()
        return getattr(res, "rowcount", 0) == 1

    body_obj = {
        "id": str(delivery.id),
        "type": delivery.event_type,
        "created_at": datetime.now(UTC).isoformat(),
        "data": delivery.payload,
    }
    body = json.dumps(body_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ts = str(int(datetime.now(UTC).timestamp()))
    # Dual-read: decrypts enc:v1 ciphertext, passes legacy plaintext
    # through. A None result means corrupt ciphertext (or no crypto
    # backend) — fail the delivery, never sign with the stored blob.
    secret = decrypt_secret(endpoint.secret)
    if secret is None:
        _finish_delivery(status="failed", last_error="webhook secret undecryptable")
        logger.warning(
            "webhook_delivery_no_secret id=%s encrypted=%s",
            delivery_id,
            is_encrypted(endpoint.secret),
        )
        return
    sig = sign_payload(secret, body, ts)

    # Enforce HTTPS and SSRF validation at delivery time before making the outbound request.
    try:
        scheme = urlparse(endpoint.url).scheme.lower()
    except ValueError:
        scheme = ""
    if scheme != "https":
        _finish_delivery(status="failed", last_error="blocked_scheme: webhook URL must use https")
        logger.warning(
            "webhook_delivery_blocked_scheme id=%s url=%s",
            delivery_id,
            _redact_url_queries(endpoint.url),
        )
        return
    try:
        validated = validate_url_for_fetch(endpoint.url, resolve_dns=True)
    except SSRFError as exc:
        _finish_delivery(
            status="failed", last_error=_redact_url_queries(f"blocked_address: {exc}")[:2000]
        )
        logger.warning(
            "webhook_delivery_blocked id=%s url=%s error=%s",
            delivery_id,
            _redact_url_queries(endpoint.url),
            exc,
        )
        return

    try:
        resp = pinned_post(
            endpoint.url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-MTW-Timestamp": ts,
                "X-MTW-Signature": sig,
                "User-Agent": "WebObserver-Webhooks/1.0",
            },
            timeout=15.0,
            retry_exceptions=(httpx.ConnectError, httpx.ConnectTimeout),
            resolved_ips=validated.resolved_ips,
            max_response_bytes=65_536,
            truncate_on_limit=True,
            client_cls=httpx.Client,
        )
        if 200 <= resp.status_code < 300:
            _finish_delivery(
                response_code=resp.status_code,
                status="sent",
                last_error=None,
            )
            return
        # Handle Retry-After header for 429 / 503
        retry_after = None
        if resp.status_code in (429, 503):
            ra = resp.headers.get("Retry-After", "")
            try:
                retry_after = int(ra.strip())
                if retry_after < 0 or retry_after > 3600:
                    retry_after = None
            except (ValueError, AttributeError):
                retry_after = None
        error_text = _redact_url_queries(f"HTTP {resp.status_code}: {resp.text[:500]}")
        if retry_after is not None:
            error_text += f" (retry_after={retry_after}s)"
        if not _is_retryable_status(resp.status_code):
            # The receiver rejected the request itself (bad URL, auth, gone...).
            # Re-sending the identical payload cannot succeed, so stop here.
            _finish_delivery(
                response_code=resp.status_code,
                status="failed",
                last_error=error_text[:2000],
            )
            logger.warning(
                "webhook_delivery_rejected id=%s status=%d", delivery_id, resp.status_code
            )
            return
        next_status = "pending" if claimed_attempts < 5 else "failed"
        won = _finish_delivery(
            response_code=resp.status_code,
            status=next_status,
            last_error=error_text[:2000],
        )
        if won and next_status == "pending":
            # Ask Dramatiq to redeliver after our own backoff (or the receiver's
            # Retry-After). Without an explicit delay its generic 15s-doubling
            # backoff applied and the computed value was only logged.
            backoff = retry_after if retry_after is not None else _backoff_seconds(claimed_attempts)
            logger.info(
                "webhook_delivery_retry id=%s attempt=%d backoff=%ds status=%d",
                delivery_id,
                claimed_attempts,
                backoff,
                resp.status_code,
            )
            raise Retry(f"webhook retry pending: HTTP {resp.status_code}", delay=backoff * 1000)
    except Retry:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        next_status = "pending" if claimed_attempts < 5 else "failed"
        won = _finish_delivery(
            status=next_status,
            last_error=_redact_url_queries(str(exc))[:2000],
        )
        logger.exception("webhook_delivery_failed id=%s", delivery_id)
        if won and next_status == "pending":
            raise Retry(
                f"webhook delivery error: {type(exc).__name__}",
                delay=_backoff_seconds(claimed_attempts) * 1000,
            ) from exc
