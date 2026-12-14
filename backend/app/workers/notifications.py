"""Notification outbox delivery worker (email, Slack, Discord)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

import dramatiq
import httpx
from sqlalchemy import update as sa_update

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


def _resolve_screenshot_ref(payload: dict) -> tuple[str | None, str | None]:
    """Return ``(display_ref, https_image_url)`` for a payload screenshot_path."""
    screenshot_path = payload.get("screenshot_path")
    if not isinstance(screenshot_path, str) or not screenshot_path.strip():
        return None, None
    screenshot_path = screenshot_path.strip()
    try:
        from app.services.storage import presigned_get_url

        signed = presigned_get_url(screenshot_path, expires_in=86_400)
        if isinstance(signed, str) and signed.startswith("https://"):
            return signed, signed
    except Exception:  # noqa: BLE001 - local storage or signing error falls back to path/app URL
        pass
    frontend_url = (getattr(settings, "frontend_url", None) or "").strip().rstrip("/")
    change_id = payload.get("change_event_id")
    if frontend_url and change_id:
        return f"{frontend_url}/changes/{change_id} ({screenshot_path})", None
    return screenshot_path, None


@dramatiq.actor(queue_name="notifications", max_retries=5, time_limit=60_000)
def deliver_outbox_message(outbox_id: str) -> None:
    from sqlalchemy.orm.attributes import flag_modified

    with SessionLocal() as db:
        outbox = db.get(NotificationOutbox, UUID(outbox_id))
        if outbox is None:
            return
        if outbox.status in (
            OutboxStatus.SENT.value,
            OutboxStatus.FAILED.value,
        ):
            return
        if outbox.attempts >= OUTBOX_MAX_ATTEMPTS:
            outbox.status = OutboxStatus.FAILED.value
            if not outbox.last_error:
                outbox.last_error = (
                    f"retries exhausted ({outbox.attempts} attempts); marking permanently failed"
                )
            outbox.updated_at = datetime.now(UTC)
            db.commit()
            logger.error(
                "outbox_attempts_exhausted outbox_id=%s attempts=%d",
                outbox_id,
                outbox.attempts,
            )
            return

        # Claim the row atomically: only a PENDING row may transition to
        # PROCESSING. Dramatiq is at-least-once, so a redelivered message
        # racing a live attempt (or a reaper-enqueued duplicate) sees rowcount
        # 0 and exits instead of double-delivering.
        claim = db.execute(
            sa_update(NotificationOutbox)
            .where(
                NotificationOutbox.id == outbox.id,
                NotificationOutbox.status == OutboxStatus.PENDING.value,
            )
            .values(
                status=OutboxStatus.PROCESSING.value,
                attempts=NotificationOutbox.attempts + 1,
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()
        # rowcount exists on CursorResult; the Result stub omits it.
        if claim.rowcount != 1:  # type: ignore[attr-defined]
            return
        # Reload the claimed fields (ORM copy is stale after the bulk UPDATE).
        db.refresh(outbox)
        if outbox.attempts > OUTBOX_MAX_ATTEMPTS:
            outbox.status = OutboxStatus.FAILED.value
            outbox.last_error = (
                f"retries exhausted ({outbox.attempts} attempts); marking permanently failed"
            )
            db.commit()
            logger.error(
                "outbox_attempts_exhausted outbox_id=%s attempts=%d",
                outbox_id,
                outbox.attempts,
            )
            return

        channel = db.get(NotificationChannel, outbox.channel_id)
        if channel is None or not channel.enabled:
            # Claim already set PROCESSING and counted the attempt.
            outbox.status = OutboxStatus.FAILED.value
            outbox.last_error = "Channel missing or disabled"
            db.commit()
            return

        payload = outbox.payload or {}
        channel_type = (payload.get("channel_type") or channel.type or "email").lower()
        kind = payload.get("kind") or "change"
        label = {
            "monitor_failure": "Failure",
            "digest": "Digest",
        }.get(kind, "Change")

        title = f"[Web Observer] {label}: {payload.get('monitor_name', 'workspace')}"
        body_lines = [
            f"*Monitor:* {payload.get('monitor_name')}",
            f"*URL:* {payload.get('url')}",
            f"*Category:* {payload.get('category') or 'n/a'}",
        ]
        if payload.get("watch_note"):
            body_lines.append(f"*Watching:* {payload.get('watch_note')}")
        summary_text = payload.get("ai_summary") or payload.get("summary") or "Content changed"
        if payload.get("title"):
            body_lines.append(f"*Title:* {payload.get('title')}")
        if payload.get("impact"):
            body_lines.append(f"*Impact:* {payload.get('impact')}")
        body_lines.append(f"*Summary:* {summary_text}")
        # list_items diffs are link-rich ("+ [title](url)") — render them as
        # plain mrkdwn so Slack/Discord turn them into clickable links, mirroring
        # webdog's readable added/removed list. Code-fenced diffs are kept for
        # the text/visual modes where raw +/- lines are more useful.
        mode = payload.get("mode")
        diff = payload.get("diff")
        if diff:
            if mode in LIST_DIFF_MODES:
                # List-mode diffs are link-rich ("+ [title](url)") — render them
                # as plain mrkdwn so Slack/Discord turn them into clickable
                # links, mirroring webdog's readable added/removed list.
                # Code-fenced diffs are kept for the text/visual modes where
                # raw +/- lines are more useful.
                body_lines.append("")
                body_lines.append("*Changes:*")
                body_lines.append(str(diff))
            else:
                body_lines.append("")
                body_lines.append("*Diff (truncated):*")
                body_lines.append(f"```{str(diff)[:2500]}```")
        screenshot_ref, screenshot_url = _resolve_screenshot_ref(payload)
        if screenshot_ref:
            body_lines.append(f"*Screenshot:* {screenshot_ref}")
        if payload.get("body"):
            body_lines.append(str(payload.get("body"))[:8000])
        body = "\n".join(line for line in body_lines if line is not None)
        # Plain-text variant for email (strip simple markdown markers)
        plain_body = body.replace("*", "").replace("```", "")
        to_addr = payload.get("to") or channel.address
        workspace = db.get(Workspace, outbox.workspace_id)

        # Defense-in-depth: rows created without enqueue-time reservation (e.g.
        # legacy outbox rows) must claim a quota slot atomically before sending.
        if not payload.get("_quota_reserved"):
            if not try_reserve_notification_slot(db, workspace or outbox.workspace_id):
                outbox.status = OutboxStatus.FAILED.value
                outbox.last_error = "Daily notification quota exceeded"
                outbox.updated_at = datetime.now(UTC)
                db.commit()
                logger.warning(
                    "notification_delivery_quota_exceeded outbox_id=%s workspace_id=%s",
                    outbox_id,
                    outbox.workspace_id,
                )
                return
            updated_payload = dict(payload)
            updated_payload["_quota_reserved"] = True
            outbox.payload = updated_payload
            flag_modified(outbox, "payload")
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

                ws_api_key = _decrypt(workspace.resend_api_key) if workspace else None
                ws_from = workspace.email_from if workspace else None
                provider_id = send_email(
                    to=to_addr,
                    subject=title,
                    text=plain_body,
                    api_key=ws_api_key,
                    from_addr_override=ws_from,
                )

            outbox.status = OutboxStatus.SENT.value
            outbox.last_error = None
            outbox.updated_at = datetime.now(UTC)
            db.add(
                NotificationDelivery(
                    outbox_id=outbox.id,
                    channel_id=channel.id,
                    provider_message_id=provider_id,
                    status="sent",
                )
            )
            db.commit()
            logger.info(
                "notification_sent outbox_id=%s type=%s to=%s",
                outbox_id,
                channel_type,
                to_addr[:80],
            )
        except Exception as exc:  # noqa: BLE001
            # Exhausted attempts (counted by the claim above plus dramatiq's
            # own retries) become terminal: no more re-entering, the row parks
            # in FAILED for visibility. Keep raising to dramatiq until the cap.
            if outbox.attempts >= OUTBOX_MAX_ATTEMPTS:
                outbox.status = OutboxStatus.FAILED.value
                outbox.last_error = str(exc)[:2000]
                outbox.updated_at = datetime.now(UTC)
                db.commit()
                logger.exception(
                    "notification_failed_permanently outbox_id=%s attempts=%d",
                    outbox_id,
                    outbox.attempts,
                )
                return
            outbox.status = OutboxStatus.PENDING.value
            outbox.last_error = str(exc)[:2000]
            outbox.updated_at = datetime.now(UTC)
            db.commit()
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
    from sqlalchemy import select

    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=older_than_seconds)
    retry_cutoff = now - timedelta(seconds=max(older_than_seconds, OUTBOX_RETRY_STUCK_SECONDS))
    stuck = db.scalars(
        select(NotificationOutbox).where(
            NotificationOutbox.status.in_(
                [OutboxStatus.PROCESSING.value, OutboxStatus.PENDING.value]
            ),
            NotificationOutbox.available_at <= cutoff,
        )
    ).all()

    reaped = 0
    exhausted_marked = 0
    enqueued: list[str] = []
    for outbox in stuck:
        stamp = outbox.updated_at or outbox.created_at or cutoff
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if stamp > cutoff:
            continue
        old_status = outbox.status
        if outbox.attempts >= OUTBOX_MAX_ATTEMPTS:
            # Budget exhausted: park permanently instead of looping forever.
            outbox.status = OutboxStatus.FAILED.value
            if not outbox.last_error:
                outbox.last_error = f"retries exhausted ({outbox.attempts} attempts)"
            db.flush()
            exhausted_marked += 1
            logger.warning(
                "outbox_attempts_exhausted_at_reap outbox_id=%s attempts=%d",
                outbox.id,
                outbox.attempts,
            )
            continue
        # Live retries stay undisturbed within the backoff window; once stale
        # past retry_cutoff, assume the delayed Redis task was lost and rescue.
        if (
            old_status == OutboxStatus.PENDING.value
            and outbox.attempts > 0
            and stamp > retry_cutoff
        ):
            continue
        claim = db.execute(
            sa_update(NotificationOutbox)
            .where(
                NotificationOutbox.id == outbox.id,
                NotificationOutbox.status == old_status,
                NotificationOutbox.attempts == outbox.attempts,
                NotificationOutbox.updated_at == outbox.updated_at,
            )
            .values(
                status=OutboxStatus.PENDING.value,
                updated_at=datetime.now(UTC),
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
        )
    except SSRFError as exc:
        raise ValueError(f"Blocked webhook address: {exc}") from exc


def _send_slack(webhook_url: str, title: str, body: str, screenshot_url: str | None = None) -> str:
    """Post a Block Kit message to a Slack incoming webhook."""
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title[:150], "emoji": True},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": body[:2900]},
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
        "text": f"{title}\n{body[:500]}",  # notification fallback
        "blocks": blocks,
    }
    resp = _pinned_post(webhook_url, payload)
    resp.raise_for_status()
    return "slack"


def _send_discord(
    webhook_url: str, title: str, body: str, screenshot_url: str | None = None
) -> str:
    content = f"**{title}**\n```\n{body[:1800]}\n```"
    payload: dict = {"content": content}
    if screenshot_url and screenshot_url.startswith("https://"):
        payload["embeds"] = [{"image": {"url": screenshot_url}}]
    resp = _pinned_post(webhook_url, payload)
    resp.raise_for_status()
    return "discord"
