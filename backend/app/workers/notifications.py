"""Notification outbox delivery worker (email, Slack, Discord)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

import dramatiq
import httpx
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import load_only

from app.config import get_settings
from app.db import SessionLocal
from app.models import NotificationChannel, NotificationDelivery, NotificationOutbox, Workspace
from app.models.entities import LIST_DIFF_MODES, OutboxStatus
from app.services.email import send_email
from app.services.usage import try_reserve_notification_slot
from app.workers.broker import redis_broker  # noqa: F401

logger = logging.getLogger(__name__)
settings = get_settings()

# Hard ceiling on outbox delivery attempts. Must match Dramatiq's execution
# budget (1 initial run + max_retries=5 = 6 attempts) so an exhausted row
# transitions to terminal FAILED instead of sitting PENDING forever.
OUTBOX_MAX_ATTEMPTS = 6
OUTBOX_RETRY_STUCK_SECONDS = 2700  # > Dramatiq retry window; rescues lost Redis retries
OUTBOX_REAP_BATCH_SIZE = 100


def _resolve_screenshot_ref(payload: dict) -> tuple[str | None, str | None]:
    """Return ``(display_ref, https_image_url)`` for a payload screenshot_path."""
    screenshot_path = payload.get("screenshot_path")
    if not isinstance(screenshot_path, str) or not screenshot_path.strip():
        return None, None
    screenshot_path = screenshot_path.strip()
    try:
        from app.services.storage import StorageError, object_exists, presigned_get_url

        if not object_exists(screenshot_path):
            return None, None
        signed = presigned_get_url(screenshot_path, expires_in=86_400)
        if isinstance(signed, str) and signed.startswith("https://"):
            return signed, signed
    except StorageError as exc:
        if exc.code != "local_not_supported":
            return None, None
    except Exception:  # noqa: BLE001 - missing check or signing error skips URL
        return None, None
    frontend_url = (getattr(settings, "frontend_url", None) or "").strip().rstrip("/")
    change_id = payload.get("change_event_id")
    if frontend_url and change_id:
        return f"{frontend_url}/changes/{change_id} ({screenshot_path})", None
    return screenshot_path, None


@dramatiq.actor(queue_name="notifications", max_retries=5, time_limit=60_000)
def deliver_outbox_message(outbox_id: str) -> None:
    with SessionLocal() as db:
        outbox = db.get(NotificationOutbox, UUID(outbox_id))
        if outbox is None:
            return
        if outbox.status in (
            OutboxStatus.SENT.value,
            OutboxStatus.FAILED.value,
            OutboxStatus.PROCESSING.value,
        ):
            return
        if outbox.attempts >= OUTBOX_MAX_ATTEMPTS:
            # Fenced transition: only mark exhausted if the row is still
            # PENDING so a concurrent live worker cannot be aborted.
            # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
            res = db.execute(
                sa_update(NotificationOutbox)
                .where(
                    NotificationOutbox.id == outbox.id,
                    NotificationOutbox.status == OutboxStatus.PENDING.value,
                    NotificationOutbox.attempts >= OUTBOX_MAX_ATTEMPTS,
                )
                .values(
                    status=OutboxStatus.FAILED.value,
                    last_error=(
                        outbox.last_error
                        or f"retries exhausted ({outbox.attempts} attempts); marking permanently failed"
                    ),
                    updated_at=datetime.now(UTC),
                )
            )
            db.commit()
            if getattr(res, "rowcount", 0) == 1:
                logger.error(
                    "outbox_attempts_exhausted outbox_id=%s attempts=%d",
                    outbox_id,
                    outbox.attempts,
                )
            return

        # Claim the row atomically: only a PENDING row under the attempt cap may
        # transition to PROCESSING. Dramatiq is at-least-once, so a redelivered
        # message racing a live attempt (or a reaper-enqueued duplicate) sees
        # None and exits instead of double-delivering.
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        claim_stmt = (
            sa_update(NotificationOutbox)
            .where(
                NotificationOutbox.id == outbox.id,
                NotificationOutbox.status == OutboxStatus.PENDING.value,
                NotificationOutbox.attempts < OUTBOX_MAX_ATTEMPTS,
            )
            .values(
                status=OutboxStatus.PROCESSING.value,
                attempts=NotificationOutbox.attempts + 1,
                updated_at=datetime.now(UTC),
            )
            .returning(NotificationOutbox.attempts)
        )
        claimed_row = db.execute(claim_stmt).first()
        db.commit()
        if claimed_row is None:
            return
        claimed_attempts = int(claimed_row[0])
        # Reload the claimed fields (ORM copy is stale after the bulk UPDATE).
        db.refresh(outbox)

        def _finish_outbox(*, allow_reaped_pending: bool = False, **values: object) -> bool:
            # Fence every post-claim transition on attempts == claimed_attempts
            # (and status == PROCESSING, or PENDING only when recording a
            # confirmed delivery receipt after a reaper reset without a newer
            # claim) so a resumed worker can never overwrite another attempt.
            allowed_statuses = (
                (OutboxStatus.PROCESSING.value, OutboxStatus.PENDING.value)
                if allow_reaped_pending
                else (OutboxStatus.PROCESSING.value,)
            )
            # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
            res = db.execute(
                sa_update(NotificationOutbox)
                .where(
                    NotificationOutbox.id == outbox.id,
                    NotificationOutbox.status.in_(allowed_statuses),
                    NotificationOutbox.attempts == claimed_attempts,
                )
                .values(updated_at=datetime.now(UTC), **values)
            )
            return getattr(res, "rowcount", 0) == 1

        channel = db.get(NotificationChannel, outbox.channel_id)
        if channel is None or not channel.enabled:
            # Claim already set PROCESSING and counted the attempt.
            _finish_outbox(
                status=OutboxStatus.FAILED.value,
                last_error="Channel missing or disabled",
            )
            db.commit()
            return

        payload = outbox.payload or {}
        channel_type = (payload.get("channel_type") or channel.type or "email").lower()
        kind = payload.get("kind") or "change"
        label = {
            "monitor_failure": "Failure",
            "digest": "Digest",
        }.get(kind, "Change")

        title = f"[Web Observer] {label}: {payload.get('monitor_name', 'workspace')}".replace(
            "\r", " "
        ).replace("\n", " ")
        if kind == "digest":
            digest_text = str(payload.get("body") or payload.get("summary") or "Digest ready")
            body = digest_text[:8000]
            if len(digest_text) > 8000:
                body += "\n…(truncated — open the app Alerts inbox for the full digest)"
            plain_body = body
        else:
            labeled_fields: list[tuple[str, str]] = [
                ("Monitor", str(payload.get("monitor_name"))),
                ("URL", str(payload.get("url"))),
                ("Category", str(payload.get("category") or "n/a")),
            ]
            if payload.get("watch_note"):
                labeled_fields.append(("Watching", str(payload.get("watch_note"))))
            summary_text = payload.get("ai_summary") or payload.get("summary") or "Content changed"
            if payload.get("title"):
                labeled_fields.append(("Title", str(payload.get("title"))))
            if payload.get("impact"):
                labeled_fields.append(("Impact", str(payload.get("impact"))))
            labeled_fields.append(("Summary", str(summary_text)))

            body_lines = [f"*{label_name}:* {val}" for label_name, val in labeled_fields]
            plain_lines = [f"{label_name}: {val}" for label_name, val in labeled_fields]

            mode = payload.get("mode")
            diff = payload.get("diff")
            if diff:
                if mode in LIST_DIFF_MODES:
                    # List-mode diffs are link-rich ("+ [title](url)") — render them
                    # as plain mrkdwn so Slack/Discord turn them into clickable links,
                    # mirroring webdog's readable added/removed list.
                    body_lines.extend(["", "*Changes:*", str(diff)])
                    plain_lines.extend(["", "Changes:", str(diff)])
                else:
                    body_lines.extend(
                        [
                            "",
                            "*Diff (truncated):*",
                            f"```{_neutralize_code_fence(str(diff)[:2500])}```",
                        ]
                    )
                    plain_lines.extend(["", "Diff (truncated):", str(diff)[:2500]])
            screenshot_ref, screenshot_url = _resolve_screenshot_ref(payload)
            if screenshot_ref:
                body_lines.append(f"*Screenshot:* {screenshot_ref}")
                plain_lines.append(f"Screenshot: {screenshot_ref}")
            if payload.get("body"):
                extra_body = str(payload.get("body"))[:8000]
                body_lines.append(extra_body)
                plain_lines.append(extra_body)
            body = "\n".join(body_lines)
            plain_body = "\n".join(plain_lines)
        if kind == "digest":
            screenshot_url = None
        to_addr = payload.get("to") or channel.address
        workspace = db.get(Workspace, outbox.workspace_id)

        # Defense-in-depth: rows created without enqueue-time reservation (e.g.
        # legacy outbox rows) must claim a quota slot atomically before sending.
        if not payload.get("_quota_reserved"):
            if not try_reserve_notification_slot(db, workspace or outbox.workspace_id):
                _finish_outbox(
                    status=OutboxStatus.FAILED.value,
                    last_error="Daily notification quota exceeded",
                )
                db.commit()
                logger.warning(
                    "notification_delivery_quota_exceeded outbox_id=%s workspace_id=%s",
                    outbox_id,
                    outbox.workspace_id,
                )
                return
            updated_payload = dict(payload)
            updated_payload["_quota_reserved"] = True
            if not _finish_outbox(payload=updated_payload):
                db.rollback()
                return
            db.commit()

        try:
            if channel_type == "slack":
                if screenshot_url:
                    provider_id = _send_slack(to_addr, title, body, screenshot_url)
                else:
                    provider_id = _send_slack(to_addr, title, body)
            elif channel_type == "discord":
                if screenshot_url:
                    provider_id = _send_discord(to_addr, title, plain_body, screenshot_url)
                else:
                    provider_id = _send_discord(to_addr, title, plain_body)
            else:
                # Per-account (bring-your-own) Resend credentials override the
                # server-managed defaults when present.
                from app.services.crypto import decrypt_secret as _decrypt

                ws_api_key = None
                if workspace and workspace.resend_api_key:
                    ws_api_key = _decrypt(workspace.resend_api_key)
                    if ws_api_key is None:
                        raise RuntimeError("Stored Resend API key could not be decrypted")
                ws_from = workspace.email_from if workspace else None
                provider_id = send_email(
                    to=to_addr,
                    subject=title,
                    text=plain_body,
                    api_key=ws_api_key,
                    from_addr_override=ws_from,
                )

            if not _finish_outbox(
                allow_reaped_pending=True,
                status=OutboxStatus.SENT.value,
                last_error=None,
            ):
                db.rollback()
                logger.warning(
                    "notification_sent_fence_lost outbox_id=%s claimed_attempts=%d",
                    outbox_id,
                    claimed_attempts,
                )
                return
            db.commit()
            try:
                db.add(
                    NotificationDelivery(
                        outbox_id=outbox.id,
                        channel_id=channel.id,
                        provider_message_id=provider_id,
                        status="sent",
                    )
                )
                db.commit()
            except Exception as delivery_exc:  # noqa: BLE001 - delivery already sent; never resend
                db.rollback()
                logger.warning(
                    "notification_delivery_record_failed outbox_id=%s error=%s",
                    outbox_id,
                    delivery_exc,
                )
            logger.info(
                "notification_sent outbox_id=%s type=%s to=%s",
                outbox_id,
                channel_type,
                _safe_log_target(channel_type, to_addr),
            )
        except Exception as exc:  # noqa: BLE001
            # A failed db.commit() above leaves the session in PendingRollback;
            # roll back first so the failure-state UPDATE can execute cleanly.
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            # Exhausted attempts (counted by the claim above plus dramatiq's
            # own retries) become terminal: no more re-entering, the row parks
            # in FAILED for visibility. Keep raising to dramatiq until the cap.
            next_status = (
                OutboxStatus.FAILED.value
                if claimed_attempts >= OUTBOX_MAX_ATTEMPTS
                else OutboxStatus.PENDING.value
            )
            won = _finish_outbox(status=next_status, last_error=str(exc)[:2000])
            db.commit()
            if not won:
                logger.warning(
                    "notification_failure_fence_lost outbox_id=%s claimed_attempts=%d",
                    outbox_id,
                    claimed_attempts,
                )
                return
            if next_status == OutboxStatus.FAILED.value:
                logger.exception(
                    "notification_failed_permanently outbox_id=%s attempts=%d",
                    outbox_id,
                    claimed_attempts,
                )
                return
            logger.exception("notification_failed outbox_id=%s", outbox_id)
            raise


def reap_stuck_outbox_messages(db, *, older_than_seconds: int = 600) -> int:
    """Recover outbox rows whose delivery died without a live retry scheduled.

    ``deliver_outbox_message`` claims a row PENDING -> PROCESSING and commits
    before delivering; if the worker process dies hard mid-delivery the row is
    stuck in PROCESSING forever (the exception path always transitions to
    PENDING and raises to dramatiq, so a stuck PROCESSING row means no retry
    This reaper re-enqueues such rows — plus PENDING rows that were never picked
    up (attempt count 0: a lost Redis message after a restart) and PENDING rows
    with attempts > 0 stale beyond ``OUTBOX_RETRY_STUCK_SECONDS`` (whose delayed
    retry task was lost). Within that backoff window, live retries stay
    undisturbed so re-enqueueing cannot race them; after the attempt budget is
    exhausted rows become terminal FAILED instead of looping forever.

    ``updated_at`` is used when present, otherwise ``created_at``.

    Returns the number of rows re-enqueued (terminal FAILED rows excluded).
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=older_than_seconds)
    retry_cutoff = now - timedelta(seconds=max(older_than_seconds, OUTBOX_RETRY_STUCK_SECONDS))
    effective_ts = func.coalesce(NotificationOutbox.updated_at, NotificationOutbox.created_at)
    stmt = (
        select(NotificationOutbox)
        .options(
            load_only(
                NotificationOutbox.id,
                NotificationOutbox.status,
                NotificationOutbox.attempts,
                NotificationOutbox.updated_at,
                NotificationOutbox.created_at,
                NotificationOutbox.last_error,
            )
        )
        .where(
            NotificationOutbox.available_at <= cutoff,
            (
                (NotificationOutbox.status == OutboxStatus.PROCESSING.value)
                & ((effective_ts.is_(None)) | (effective_ts <= cutoff))
            )
            | (
                (NotificationOutbox.status == OutboxStatus.PENDING.value)
                & (
                    (
                        (NotificationOutbox.attempts == 0)
                        & ((effective_ts.is_(None)) | (effective_ts <= cutoff))
                    )
                    | (
                        (NotificationOutbox.attempts >= OUTBOX_MAX_ATTEMPTS)
                        & ((effective_ts.is_(None)) | (effective_ts <= cutoff))
                    )
                    | (
                        (NotificationOutbox.attempts > 0)
                        & (NotificationOutbox.attempts < OUTBOX_MAX_ATTEMPTS)
                        & ((effective_ts.is_(None)) | (effective_ts <= retry_cutoff))
                    )
                )
            ),
        )
        .order_by(effective_ts.asc())
        .limit(OUTBOX_REAP_BATCH_SIZE)
    )
    get_bind = getattr(db, "get_bind", None)
    if (
        callable(get_bind)
        and getattr(getattr(get_bind(), "dialect", None), "name", None) == "postgresql"
    ):
        stmt = stmt.with_for_update(skip_locked=True)
    stuck = db.scalars(stmt).all()

    reaped = 0
    exhausted_marked = 0
    enqueued: list[str] = []
    for outbox in stuck:
        stamp = outbox.updated_at or getattr(outbox, "created_at", None) or cutoff
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if stamp > cutoff:
            continue
        old_status = outbox.status
        if outbox.attempts >= OUTBOX_MAX_ATTEMPTS:
            # Budget exhausted: park permanently instead of looping forever.
            # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
            exhaust_res = db.execute(
                sa_update(NotificationOutbox)
                .where(
                    NotificationOutbox.id == outbox.id,
                    NotificationOutbox.status == old_status,
                    NotificationOutbox.attempts == outbox.attempts,
                )
                .values(
                    status=OutboxStatus.FAILED.value,
                    last_error=outbox.last_error
                    or f"retries exhausted ({outbox.attempts} attempts)",
                    updated_at=now,
                )
            )
            if getattr(exhaust_res, "rowcount", 0) == 1:
                outbox.status = OutboxStatus.FAILED.value
                exhausted_marked += 1
                logger.warning(
                    "outbox_attempts_exhausted_at_reap outbox_id=%s attempts=%d",
                    outbox.id,
                    outbox.attempts,
                )
            continue
        if (
            old_status == OutboxStatus.PENDING.value
            and outbox.attempts > 0
            and stamp > retry_cutoff
        ):
            continue
        # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
        claim = db.execute(
            sa_update(NotificationOutbox)
            .where(
                NotificationOutbox.id == outbox.id,
                NotificationOutbox.status == old_status,
                NotificationOutbox.attempts == outbox.attempts,
                NotificationOutbox.updated_at.is_(None)
                if outbox.updated_at is None
                else NotificationOutbox.updated_at == outbox.updated_at,
            )
            .values(
                status=OutboxStatus.PENDING.value,
                updated_at=now,
            )
        )
        if getattr(claim, "rowcount", 0) != 1:
            continue
        enqueued.append(str(outbox.id))
        reaped += 1
        logger.warning(
            "reaped_stuck_outbox outbox_id=%s old_status=%s attempts=%d",
            outbox.id,
            old_status,
            outbox.attempts,
        )

    if reaped or exhausted_marked:
        # Commit BEFORE enqueueing: the worker's PENDING -> PROCESSING claim
        # must be able to see the durable row, otherwise a fast pick-up sees
        # the stale pre-commit status, drops the message, and the row sits
        # until the next reaper cycle.
        db.commit()
        for outbox_id in enqueued:
            try:
                deliver_outbox_message.send(outbox_id)
            except Exception:  # noqa: BLE001 - isolate broker failure per row
                logger.exception("reaped_outbox_enqueue_failed outbox_id=%s", outbox_id)
    return reaped


def _pinned_post(url: str, payload: dict, *, timeout: float = 30.0) -> httpx.Response:
    """POST a JSON payload to a validated, IP-pinned URL (SSRF-safe delivery)."""
    from app.security.ssrf import SSRFError, pinned_post

    if not url.startswith("https://"):
        raise ValueError("Webhook URL must be https")
    try:
        # Only retry across IPs on connect failures so non-idempotent chat webhooks
        # never double-post after a ReadTimeout or mid-response transport error.
        return pinned_post(
            url,
            payload=payload,
            timeout=timeout,
            retry_exceptions=(httpx.ConnectError, httpx.ConnectTimeout),
            max_response_bytes=65_536,
            truncate_on_limit=True,
        )
    except SSRFError as exc:
        raise ValueError(f"Blocked webhook address: {exc}") from exc


def _safe_log_target(channel_type: str, address: str) -> str:
    if channel_type in ("slack", "discord"):
        from urllib.parse import urlparse

        host = (urlparse(address).hostname or "").strip()
        return f"webhook://{host or 'redacted'}"
    if "@" in address:
        local, _, domain = address.partition("@")
        prefix = local[:1] if local else ""
        return f"{prefix}***@{domain[:64]}"
    return "redacted"


def _escape_slack_mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _neutralize_code_fence(text: str) -> str:
    return text.replace("```", "`\u200b``")


def _truncate_chat_body(body: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(body) <= limit:
        return body
    suffix = "\n…(truncated — open Alerts inbox for full detail)"
    if limit < len(suffix):
        return body[:limit]
    return body[: limit - len(suffix)] + suffix


def _send_slack(webhook_url: str, title: str, body: str, screenshot_url: str | None = None) -> str:
    """Post a Block Kit message to a Slack incoming webhook."""
    safe_body = _escape_slack_mrkdwn(_truncate_chat_body(body, 2900))
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title[:150], "emoji": True},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": safe_body},
        },
    ]
    if screenshot_url and screenshot_url.startswith("https://"):
        blocks.append(
            {
                "type": "image",
                "image_url": screenshot_url,
                "alt_text": title[:150],
            }
        )
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "Web Observer · open the app Alerts inbox for full detail",
                }
            ],
        }
    )
    payload = {
        "text": _escape_slack_mrkdwn(f"{title}\n{body[:500]}"),  # notification fallback
        "blocks": blocks,
    }
    resp = _pinned_post(webhook_url, payload)
    resp.raise_for_status()
    return "slack"


def _send_discord(
    webhook_url: str, title: str, body: str, screenshot_url: str | None = None
) -> str:
    safe_title = title.replace("\r", " ").replace("\n", " ").replace("`", "'")
    wrapper_len = len(f"**{safe_title}**\n```\n\n```")
    if wrapper_len > 2000:
        safe_title = safe_title[: max(0, 2000 - len("****\n```\n\n```"))]
        safe_body = ""
    else:
        safe_body = _truncate_chat_body(_neutralize_code_fence(body), 2000 - wrapper_len)
    content = f"**{safe_title}**\n```\n{safe_body}\n```"
    payload: dict = {"content": content, "allowed_mentions": {"parse": []}}
    if screenshot_url and screenshot_url.startswith("https://"):
        payload["embeds"] = [{"image": {"url": screenshot_url}}]
    resp = _pinned_post(webhook_url, payload)
    resp.raise_for_status()
    return "discord"
