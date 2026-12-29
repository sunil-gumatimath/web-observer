from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import __version__
from app.config import get_settings
from app.db import Base, engine, get_db
from app.observability import init_error_tracking
from app.rate_limit import limiter, rate_limit_exceeded_handler
from app.schemas import HealthResponse
from app.workers.broker import redis_broker  # noqa: F401

logger = logging.getLogger(__name__)
settings = get_settings()
init_error_tracking(settings)

Db = Annotated[Session, Depends(get_db)]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(level=settings.log_level)
    # Only auto-create tables in development/test — production schema is managed by Alembic.
    # This prevents silent drift where a new model field appears via create_all without a migration.
    if settings.is_development or settings.app_env in ("test", "testing"):
        Base.metadata.create_all(bind=engine)
    logger.info("web-observer api starting version=%s env=%s", __version__, settings.resolved_env)
    yield


_is_dev = settings.is_development or settings.app_env in ("test", "testing")
app = FastAPI(
    title="Web Observer API",
    version=__version__,
    lifespan=lifespan,
    docs_url="/docs" if _is_dev else None,
    redoc_url="/redoc" if _is_dev else None,
    openapi_url="/openapi.json" if _is_dev else None,
)

# Rate limiting (slowapi): shared via Redis when available so multi-worker deploys agree.
app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    # slowapi's handler signature is narrower than starlette's
    # ExceptionHandler protocol; runtime dispatch is exact-match.
    rate_limit_exceeded_handler,  # type: ignore[arg-type]
)
# SlowAPIMiddleware is what enforces limiter.default_limits on every route.
# Without it, only routes carrying an explicit @limiter.limit decorator are
# throttled and the declared default (60/minute) never applies — leaving
# expensive endpoints (SSE streams, exports, imports, redeem) un-throttled.
# Decorated routes keep their explicit (stricter) limits.
app.add_middleware(SlowAPIMiddleware)


@app.middleware("http")
async def _security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if not _is_dev:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


_SKIP_RL_PRINCIPAL_PATHS = frozenset({"/health", "/ready", "/api/v1/auth/status"})


@app.middleware("http")
async def _rate_limit_principal_middleware(request: Request, call_next):
    """Populate verified request.state.auth_principal before SlowAPIMiddleware."""
    path = request.url.path
    if request.method in ("GET", "HEAD", "OPTIONS") and (
        path in _SKIP_RL_PRINCIPAL_PATHS or path.startswith("/api/v1/public/assets/")
    ):
        return await call_next(request)
    if getattr(request.state, "auth_principal", None) is None:
        from starlette.concurrency import run_in_threadpool

        from app.auth import _extract_bearer_token, resolve_principal_for_rate_limit
        from app.rate_limit import allow_pre_auth_bearer, record_failed_bearer_attempt

        has_bearer, _token = _extract_bearer_token(request.headers.get("authorization"))
        if has_bearer:
            allowed = await run_in_threadpool(allow_pre_auth_bearer, request)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded: too many authentication attempts"},
                    headers={
                        "Retry-After": "60",
                        "X-Content-Type-Options": "nosniff",
                    },
                )

        principal = await run_in_threadpool(resolve_principal_for_rate_limit, request)
        if principal is not None:
            request.state.auth_principal = principal
        elif has_bearer and getattr(request.state, "_bearer_auth_rejected", False):
            await run_in_threadpool(record_failed_bearer_attempt, request)
    return await call_next(request)


def _cors_origins() -> list[str]:
    """Explicit CORS allow-list from config: CORS_ORIGINS + FRONTEND_URL.

    No regex/wildcard matching: every allowed origin is enumerated here so
    a credentialed (`allow_credentials=True`) API never trusts an arbitrary
    subdomain. Vercel preview deployments must be listed explicitly via
    CORS_ORIGINS / FRONTEND_URL.
    """
    return settings.cors_origin_list


# Enumerated instead of "*": the wildcard is broader than the API needs, and it
# is combined with allow_credentials=True. The origin list above is the real
# security boundary; these lists just keep preflight responses honest.
# X-Internal-Token is the dev/no-OAuth auth header sent by the frontend client.
_ALLOWED_METHODS = ["GET", "POST", "PATCH", "DELETE", "OPTIONS"]
_ALLOWED_HEADERS = [
    "Authorization",
    "Content-Type",
    "X-Internal-Token",
    "Accept",
]


class _UnhandledExceptionMiddleware:
    """Catch unhandled HTTP exceptions *inside* CORSMiddleware.

    ``@app.exception_handler(Exception)`` attaches to Starlette's outermost
    ``ServerErrorMiddleware`` (outside ``CORSMiddleware``), so a JSON 500
    emitted there lacks ``access-control-allow-origin`` and looks like a CORS
    block in browsers. Intercepting unhandled exceptions inside the user
    middleware stack lets ``CORSMiddleware`` attach CORS headers to the 500.
    """

    def __init__(self, asgi_app) -> None:
        self.app = asgi_app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        response_started = False

        async def _send(message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as exc:
            if response_started:
                raise
            if settings.sentry_dsn:
                try:
                    import sentry_sdk

                    sentry_sdk.capture_exception(exc)
                except Exception:  # noqa: BLE001
                    pass
            request = Request(scope, receive=receive)
            response = await unhandled_exception_handler(request, exc)
            await response(scope, receive, send)


_IMPORT_BODY_PATH_RE = re.compile(r"^/api/v1/workspaces/[^/]+/monitors/import/?$")
_DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024
_IMPORT_MAX_BODY_BYTES = 16 * 1024 * 1024


class _MaxRequestBodyMiddleware:
    """Reject oversized HTTP request bodies before JSON/form parsing."""

    def __init__(
        self,
        asgi_app,
        *,
        max_bytes: int = _DEFAULT_MAX_BODY_BYTES,
        import_max_bytes: int = _IMPORT_MAX_BODY_BYTES,
    ) -> None:
        self.app = asgi_app
        self.max_bytes = max_bytes
        self.import_max_bytes = import_max_bytes

    def _limit_for_scope(self, scope) -> int:
        if (scope.get("method") or "").upper() == "POST" and _IMPORT_BODY_PATH_RE.match(
            scope.get("path") or ""
        ):
            return max(self.max_bytes, self.import_max_bytes)
        return self.max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit_bytes = self._limit_for_scope(scope)
        nosniff_headers = {"X-Content-Type-Options": "nosniff"}
        for key, value in scope.get("headers") or ():
            if key.lower() == b"content-length":
                raw_cl = value.decode("latin-1").strip()
                if not (raw_cl.isascii() and raw_cl.isdigit()):
                    resp = JSONResponse(
                        status_code=400,
                        content={"detail": "Invalid Content-Length header"},
                        headers=nosniff_headers,
                    )
                    await resp(scope, receive, send)
                    return
                content_length = int(raw_cl)
                if content_length > limit_bytes:
                    resp = JSONResponse(
                        status_code=413,
                        content={"detail": "Request body too large"},
                        headers=nosniff_headers,
                    )
                    await resp(scope, receive, send)
                    return

        received = 0
        too_large = False
        response_started = False

        async def _bounded_receive():
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                received += len(body)
                if received > limit_bytes:
                    too_large = True
                    raise _BodyTooLarge()
            return message

        async def _send(message) -> None:
            nonlocal response_started
            # FastAPI's body-parse handler converts exceptions from receive()
            # into a generic 400; suppress any post-limit error response so we
            # return a consistent 413 across both declared and streamed bodies.
            if too_large and not response_started:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, _bounded_receive, _send)
        except _BodyTooLarge:
            if not too_large or response_started:
                raise
        except BaseExceptionGroup as eg:
            matched, rest = eg.split(_BodyTooLarge)
            if matched is None or rest is not None or not too_large or response_started:
                raise
        if too_large and not response_started:
            resp = JSONResponse(
                status_code=413,
                content={"detail": "Request body too large"},
                headers=nosniff_headers,
            )
            await resp(scope, receive, send)


class _BodyTooLarge(Exception):
    pass


# Registered before CORSMiddleware so CORSMiddleware wraps it (last added = outermost).
app.add_middleware(_MaxRequestBodyMiddleware)
app.add_middleware(_UnhandledExceptionMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=_ALLOWED_METHODS,
    allow_headers=_ALLOWED_HEADERS,
)

from app.routers.auth import router as auth_router  # noqa: E402
from app.routers.enterprise import router as enterprise_router  # noqa: E402
from app.routers.internal import router as internal_router  # noqa: E402
from app.routers.monitors import router as monitors_router  # noqa: E402
from app.routers.monitors_history import router as monitors_history_router  # noqa: E402
from app.routers.monitors_live import router as monitors_live_router  # noqa: E402
from app.routers.notifications import router as notifications_router  # noqa: E402
from app.routers.sharing import router as sharing_router  # noqa: E402
from app.routers.workspaces import router as workspaces_router  # noqa: E402

app.include_router(auth_router)
app.include_router(enterprise_router)
app.include_router(workspaces_router)
app.include_router(monitors_router)
app.include_router(monitors_live_router)
app.include_router(monitors_history_router)
app.include_router(notifications_router)
app.include_router(sharing_router)
app.include_router(internal_router)


@app.get("/health", response_model=HealthResponse)
@limiter.exempt
def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Return a JSON 500 instead of Starlette's bare plain-text page.

    The bare page is emitted by ServerErrorMiddleware *outside* the CORS
    middleware, so any unhandled error (e.g. a DB deadlock) surfaces to the
    browser as a confusing "blocked by CORS policy" instead of a real 500.
    Handling exceptions here keeps the response inside the CORS middleware and
    gives the frontend a parseable body to render.
    """
    logger.exception("unhandled_error path=%s method=%s", request.url.path, request.method)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@lru_cache(maxsize=1)
def _alembic_revision_info() -> tuple[frozenset[str], frozenset[str]]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = frozenset(script.get_heads())
    known = frozenset(rev.revision for rev in script.walk_revisions())
    return heads, known


@app.get("/ready", response_model=HealthResponse)
@limiter.exempt
def ready(db: Db) -> HealthResponse:
    """Liveness/readiness probe. Unauthenticated by design (load balancers /
    smoke checks call it without credentials) and cheap by design: a single
    ``SELECT 1`` ping in dev/test, plus an O(1) ``alembic_version`` head check
    outside dev/test so an unmigrated or stale database returns 503 while an
    ahead revision from a newer rolling-deploy replica stays ready."""
    try:
        db.execute(select(1))
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from exc
    if not settings.is_development and settings.app_env not in ("test", "testing"):
        try:
            current = db.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            raise HTTPException(
                status_code=503,
                detail="Database schema is not migrated",
            ) from exc
        heads, known = _alembic_revision_info()
        if current not in heads:
            if not current or current in known:
                raise HTTPException(
                    status_code=503,
                    detail="Database schema is not at head revision",
                )
            logger.warning("ready_ahead_revision current=%s heads=%s", current, sorted(heads))
    return HealthResponse(status="ready", version=__version__)


_METRICS_TTL_SECONDS = 30.0
# (monotonic timestamp, rendered body). Per-process: each API worker computes at
# most one set of aggregate queries per TTL no matter how often it is scraped.
_metrics_cache: tuple[float, str] | None = None
_metrics_lock = threading.Lock()


@app.get("/metrics")
@limiter.limit("30/minute")
def metrics(request: Request, db: Db):
    """Prometheus-compatible metrics (lightweight, no extra deps).

    The body is cached for ``_METRICS_TTL_SECONDS``: the counts below are
    sequential scans on large tables and the route is unauthenticated, so an
    uncached scrape loop would translate directly into database load.
    """
    global _metrics_cache
    from fastapi.responses import PlainTextResponse

    with _metrics_lock:
        cached = _metrics_cache
        if cached is not None and time.monotonic() - cached[0] < _METRICS_TTL_SECONDS:
            return PlainTextResponse(cached[1], media_type="text/plain; version=0.0.4")

    # Run DB aggregate queries outside _metrics_lock so slow scrapes never
    # block cache hits or serialize concurrent callers on the mutex.
    from sqlalchemy import func as _func

    from app.models import ChangeEvent as _CE
    from app.models import Monitor as _Mon
    from app.models import MonitorRun as _Run
    from app.models import NotificationOutbox as _Outbox
    from app.models import WebhookDelivery as _WD

    metrics_ok = True
    try:
        from datetime import UTC as _UTC
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        monitors_total = db.scalar(select(_func.count()).select_from(_Mon)) or 0
        since = _dt.now(_UTC) - _td(hours=24)
        runs_24h = (
            db.scalar(select(_func.count()).select_from(_Run).where(_Run.created_at >= since)) or 0
        )
        changes_24h = (
            db.scalar(select(_func.count()).select_from(_CE).where(_CE.created_at >= since)) or 0
        )
        pending_outbox = (
            db.scalar(select(_func.count()).select_from(_Outbox).where(_Outbox.status == "pending"))
            or 0
        )
        pending_webhooks = (
            db.scalar(select(_func.count()).select_from(_WD).where(_WD.status == "pending")) or 0
        )
    except Exception as exc:
        logger.warning("metrics_failed error=%s", exc)
        metrics_ok = False
        monitors_total = runs_24h = changes_24h = pending_outbox = pending_webhooks = 0

    lines = [
        "# HELP webobserver_monitors_total Total monitors",
        "# TYPE webobserver_monitors_total gauge",
        f"webobserver_monitors_total {monitors_total}",
        "# HELP webobserver_runs_24h Runs in last 24h",
        "# TYPE webobserver_runs_24h gauge",
        f"webobserver_runs_24h {runs_24h}",
        "# HELP webobserver_changes_24h Changes in last 24h",
        "# TYPE webobserver_changes_24h gauge",
        f"webobserver_changes_24h {changes_24h}",
        "# HELP webobserver_outbox_pending Pending notifications",
        "# TYPE webobserver_outbox_pending gauge",
        f"webobserver_outbox_pending {pending_outbox}",
        "# HELP webobserver_webhooks_pending Pending webhooks",
        "# TYPE webobserver_webhooks_pending gauge",
        f"webobserver_webhooks_pending {pending_webhooks}",
    ]
    body = "\n".join(lines) + "\n"
    if metrics_ok:
        # Never cache the all-zero fallback: a transient DB error must not
        # report an empty system for the next TTL.
        with _metrics_lock:
            _metrics_cache = (time.monotonic(), body)
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")
