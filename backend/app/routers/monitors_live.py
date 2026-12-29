"""Live monitor signals: the SSE event stream and the public status badge.

Split out of :mod:`app.routers.monitors` so the long-lived streaming code (its
slot accounting, heartbeat tuning, and cancellation handling) does not sit in
the middle of the CRUD handlers.
"""

from __future__ import annotations

import logging
import threading
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.models import ChangeEvent, Monitor, MonitorRun
from app.rate_limit import _key_func, limiter

from .monitors import AnyWs, Db, _get_monitor

router = APIRouter(prefix="/api/v1", tags=["monitors"])

logger = logging.getLogger(__name__)

# --- SSE tuning -------------------------------------------------------------
# Redis pub/sub delivers wakeups as workers commit; this tick is only the
# safety net, so it doubles as the worst-case latency when Redis is down.
SSE_POLL_TICK_SECONDS = 1.5
SSE_HEARTBEAT_SECONDS = 15.0
SSE_ACCESS_RECHECK_SECONDS = 30.0
# Long-lived but not immortal. The client reconnects on `done`; the cap bounds
# how long a half-open connection can hold a slot.
SSE_MAX_LIFETIME_SECONDS = 3600.0
# Per-API-worker process concurrent SSE stream cap per principal/IP key.
SSE_MAX_CONCURRENT_STREAMS = 5

_sse_streams_lock = threading.Lock()
_sse_active_streams: dict[str, int] = {}


def _acquire_sse_slot(key: str) -> bool:
    with _sse_streams_lock:
        current = _sse_active_streams.get(key, 0)
        if current >= SSE_MAX_CONCURRENT_STREAMS:
            return False
        _sse_active_streams[key] = current + 1
        return True


def _release_sse_slot(key: str) -> None:
    with _sse_streams_lock:
        current = _sse_active_streams.get(key, 0)
        if current <= 1:
            _sse_active_streams.pop(key, None)
        else:
            _sse_active_streams[key] = current - 1


def _read_live_state(
    monitor_id: UUID,
    workspace_id: UUID,
) -> tuple[bool, dict | None, dict | None]:
    """Read latest monitor run/change state on a worker thread, scoped to workspace."""
    from app.db import SessionLocal

    with SessionLocal() as s:
        exists = (
            s.scalar(
                select(Monitor.id).where(
                    Monitor.id == monitor_id,
                    Monitor.workspace_id == workspace_id,
                )
            )
            is not None
        )
        if not exists:
            return False, None, None
        run = s.scalar(
            select(MonitorRun)
            .where(
                MonitorRun.monitor_id == monitor_id,
                MonitorRun.workspace_id == workspace_id,
            )
            .order_by(MonitorRun.created_at.desc())
            .limit(1)
        )
        change = s.scalar(
            select(ChangeEvent)
            .where(
                ChangeEvent.monitor_id == monitor_id,
                ChangeEvent.workspace_id == workspace_id,
            )
            .order_by(ChangeEvent.created_at.desc())
            .limit(1)
        )
        run_data = (
            {
                "type": "run",
                "run_id": str(run.id),
                "status": run.status,
                "http_status": run.http_status,
                "latency_ms": run.latency_ms,
                "error_code": run.error_code,
            }
            if run is not None
            else None
        )
        change_data = (
            {
                "type": "change",
                "change_id": str(change.id),
                "summary": change.diff_summary,
                "ai_summary": change.ai_summary,
                "category": change.change_category,
                "is_noise": bool(change.is_noise),
            }
            if change is not None
            else None
        )
        return True, run_data, change_data


def _verify_stream_access(
    workspace_id: UUID,
    monitor_id: UUID,
    *,
    auth_header: str | None,
    session_cookie: str | None,
    internal_token: str | None,
) -> bool:
    """Re-verify caller credentials, workspace membership, and monitor existence."""
    from app.auth import _extract_bearer_token, is_valid_internal_token
    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import WorkspaceMember
    from app.services.api_keys import lookup_api_key
    from app.services.sessions import lookup_session

    settings = get_settings()
    has_bearer, token = _extract_bearer_token(auth_header)
    with SessionLocal() as s:
        authorized = False
        if has_bearer:
            if token and token.startswith("mtw_"):
                found = lookup_api_key(s, token)
                if found is not None:
                    _key_row, ws, user = found
                    if ws.id == workspace_id:
                        if user is None:
                            authorized = True
                        else:
                            authorized = (
                                s.scalar(
                                    select(WorkspaceMember.user_id).where(
                                        WorkspaceMember.workspace_id == workspace_id,
                                        WorkspaceMember.user_id == user.id,
                                    )
                                )
                                is not None
                            )
        elif session_cookie:
            found_session = lookup_session(s, session_cookie)
            if found_session is not None:
                _sess, user = found_session
                authorized = (
                    s.scalar(
                        select(WorkspaceMember.user_id).where(
                            WorkspaceMember.workspace_id == workspace_id,
                            WorkspaceMember.user_id == user.id,
                        )
                    )
                    is not None
                )
        if not authorized and not has_bearer and is_valid_internal_token(internal_token, settings):
            authorized = True

        if not authorized:
            return False
        return (
            s.scalar(
                select(Monitor.id).where(
                    Monitor.id == monitor_id,
                    Monitor.workspace_id == workspace_id,
                )
            )
            is not None
        )


@router.get("/workspaces/{workspace_id}/monitors/{monitor_id}/events")
@limiter.limit("20/minute")
def monitor_events(
    request: Request,
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
    _workspace: AnyWs,
):
    """SSE stream of run-status and change events for one monitor.

    Two defects here are why the UI used to need a manual reload:

    * The stream was a pure 1.5s DB poll capped at 120 iterations (~3 min) with
      no push path, so it went silent mid-run. Wakeups now come from Redis
      pub/sub, published by the ORM flush listener in
      :mod:`app.services.live_events` -- so a worker's commit reaches the
      browser immediately instead of on the next poll tick. The DB tick remains
      as a safety net and as the worst-case latency when Redis is down.
    * Run events were keyed on ``status`` alone, so a *new* run sharing the
      previous run's status (``queued`` -> ``queued``) emitted nothing. Now
      keyed on ``(run_id, status)``.

    Authoritative state is still read from Postgres before every emit; the
    pub/sub message is only a wakeup hint, so a dropped message costs latency,
    never correctness.
    """
    import asyncio
    import json
    import time as _time

    from app.config import get_settings
    from app.services.live_events import MonitorEventWaiter

    _get_monitor(db, workspace_id, monitor_id)
    # Release the request-scoped DB session back to the pool before starting
    # the long-lived SSE stream; gen() opens short-lived SessionLocal()s per tick.
    db.rollback()
    db.close()

    auth_header = request.headers.get("authorization")
    internal_token = request.headers.get("x-internal-token")
    session_cookie = request.cookies.get(get_settings().session_cookie_name)

    stream_key = _key_func(request)
    if not _acquire_sse_slot(stream_key):
        raise HTTPException(
            status_code=429,
            detail="Too many concurrent live-event streams open",
        )

    release_lock = threading.Lock()
    released = False

    def release_once() -> None:
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        _release_sse_slot(stream_key)

    async def gen():
        waiter = None
        last_run_key: tuple[str, str] | None = None
        last_change_id: str | None = None
        started = _time.monotonic()
        last_beat = started
        last_access_check = started
        disconnected = False

        try:
            waiter = MonitorEventWaiter(monitor_id)
            last_db_read = 0.0
            yield 'event: connected\ndata: {"ok": true}\n\n'
            while _time.monotonic() - started < SSE_MAX_LIFETIME_SECONDS:
                if await request.is_disconnected():
                    disconnected = True
                    break

                woke = await waiter.wait(SSE_POLL_TICK_SECONDS)

                now = _time.monotonic()
                if now - last_access_check >= SSE_ACCESS_RECHECK_SECONDS:
                    last_access_check = now
                    try:
                        still_allowed = await run_in_threadpool(
                            _verify_stream_access,
                            workspace_id,
                            monitor_id,
                            auth_header=auth_header,
                            session_cookie=session_cookie,
                            internal_token=internal_token,
                        )
                    except Exception:  # noqa: BLE001 - transient DB blip; retry next tick
                        logger.warning("SSE: access re-check failed, retrying", exc_info=True)
                        continue
                    if not still_allowed:
                        yield "event: done\ndata: {}\n\n"
                        return

                if now - last_beat >= SSE_HEARTBEAT_SECONDS:
                    last_beat = now
                    # Named heartbeat (not a bare comment frame) so the client
                    # can distinguish "idle but alive" from a half-open or
                    # proxy-buffered connection and resume polling.
                    yield "event: ping\ndata: {}\n\n"

                # When Redis pub/sub is live and no wakeup arrived, avoid two DB
                # queries every 1.5s; keep a 15s safety poll as a backstop.
                if (
                    not woke
                    and waiter.is_live
                    and last_db_read > 0.0
                    and (now - last_db_read) < 15.0
                ):
                    continue
                last_db_read = now

                try:
                    exists, run_data, change_data = await run_in_threadpool(
                        _read_live_state,
                        monitor_id,
                        workspace_id,
                    )
                except Exception:  # noqa: BLE001 - transient DB blip; retry next tick
                    logger.warning("SSE: state read failed, retrying", exc_info=True)
                    continue

                if not exists:
                    yield "event: done\ndata: {}\n\n"
                    return

                if run_data is not None:
                    key = (run_data["run_id"], run_data["status"])
                    if key != last_run_key:
                        last_run_key = key
                        payload = json.dumps(run_data)
                        yield f"event: run\ndata: {payload}\n\n"

                if change_data is not None and change_data["change_id"] != last_change_id:
                    last_change_id = change_data["change_id"]
                    payload = json.dumps(change_data)
                    yield f"event: change\ndata: {payload}\n\n"

            if not disconnected:
                # Lifetime cap reached: tell the client to reconnect rather
                # than leaving it waiting on a stream that will never emit.
                yield "event: done\ndata: {}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - report, then let the client reconnect
            logger.exception("SSE: stream error for monitor %s", monitor_id)
            if not disconnected:
                yield 'event: error\ndata: {"error": "stream error"}\n\n'
        finally:
            try:
                if waiter is not None:
                    await waiter.aclose()
            finally:
                release_once()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        background=BackgroundTask(release_once),
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/workspaces/{workspace_id}/monitors/{monitor_id}/badge.svg")
def monitor_badge(
    workspace_id: UUID,
    monitor_id: UUID,
    db: Db,
):
    """Public SVG badge for monitor status (no auth, cached)."""
    monitor = db.scalar(select(Monitor).where(Monitor.id == monitor_id))
    if monitor is None or monitor.workspace_id != workspace_id:
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="20"><rect width="120" height="20" fill="#555"/><text x="60" y="14" fill="#fff" text-anchor="middle" font-size="11">not found</text></svg>'
        return Response(
            content=svg,
            status_code=404,
            media_type="image/svg+xml",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "sandbox",
            },
        )
    last_change = db.scalar(
        select(ChangeEvent)
        .where(ChangeEvent.monitor_id == monitor_id)
        .order_by(ChangeEvent.created_at.desc())
        .limit(1)
    )
    last_run = db.scalar(
        select(MonitorRun)
        .where(MonitorRun.monitor_id == monitor_id)
        .order_by(MonitorRun.created_at.desc())
        .limit(1)
    )
    if last_run and last_run.status == "failed":
        color = "#e11d48"
        label = "failing"
    elif last_change and not last_change.is_noise:
        color = "#0ea5e9"
        label = "changed"
    elif monitor.enabled:
        color = "#10b981"
        label = "monitoring"
    else:
        color = "#64748b"
        label = "paused"
    # Simple badge svg
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="140" height="20"><rect width="70" height="20" fill="#555"/><rect x="70" width="70" height="20" fill="{color}"/><text x="35" y="14" fill="#fff" text-anchor="middle" font-family="Verdana" font-size="11">monitor</text><text x="105" y="14" fill="#fff" text-anchor="middle" font-family="Verdana" font-size="11">{label}</text></svg>'
    return Response(
        content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=60"}
    )
