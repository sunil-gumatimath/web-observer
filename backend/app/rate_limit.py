"""API rate limiting using slowapi.

Import `limiter` in any router to apply per-endpoint rate limits.
The limiter and exception handler are registered on the FastAPI app in main.py.
"""

from __future__ import annotations

import logging
import threading

from fastapi import Request, Response
from limits import parse as parse_limit
from limits.storage import MemoryStorage, storage_from_string
from limits.strategies import FixedWindowRateLimiter
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.responses import JSONResponse

from app.config import get_settings

logger = logging.getLogger(__name__)

_PRE_AUTH_BEARER_LIMIT = parse_limit("300/minute")
_PRE_AUTH_AUTH_FAIL_LIMIT = parse_limit("20/minute")
_pre_auth_lock = threading.Lock()
_pre_auth_memory_storage = MemoryStorage()
_pre_auth_memory_limiter = FixedWindowRateLimiter(_pre_auth_memory_storage)
_pre_auth_redis_limiter: FixedWindowRateLimiter | None = None
_pre_auth_redis_uri: str | None = None
_pre_auth_redis_retry_after: float = 0.0


def _storage_uri() -> str | None:
    """Use Redis so multi-process / multi-instance API workers share counters.

    Falls back to in-memory when redis_url is empty (tests / single-process).
    """
    settings = get_settings()
    uri = (settings.redis_url or "").strip()
    return uri or None


def _key_func(request: Request) -> str:
    """Rate-limit key from the VERIFIED principal only, else client IP.

    The principal is stashed on ``request.state.auth_principal`` by the
    verified auth dependency (:func:`app.auth.get_current_principal`).
    This function never parses tokens itself: an unverified JWT ``sub``
    is attacker-controlled input and must not allocate its own bucket
    (spoofed-sub keying would let a caller dodge per-user limits or
    collide with another user's bucket).
    """
    # Verified principal only — set by the auth dependency after checking
    # the signature / API-key hash. Anything else falls through to IP below.
    principal = getattr(request.state, "auth_principal", None)
    if principal is not None:
        ak_ws = getattr(principal, "api_key_workspace_id", None)
        if ak_ws:
            return f"apikey:{ak_ws}"
        # AuthPrincipal.user_id (or session_user_id set before route deps run)
        uid = (
            getattr(principal, "session_user_id", None)
            or getattr(principal, "user_id", None)
            or getattr(principal, "github_user_id", None)
        )
        if uid:
            return f"user:{uid}"
        if getattr(principal, "is_internal", False):
            return "internal:local"
        # Authenticated but no stable identity: share one bucket, never the IP
        # pool and never a caller-supplied claim.
        return "auth:unknown"
    return f"ip:{get_remote_address(request)}"


def _get_pre_auth_limiter() -> FixedWindowRateLimiter:
    import time

    global _pre_auth_redis_limiter, _pre_auth_redis_uri, _pre_auth_redis_retry_after
    uri = _storage_uri()
    if not uri:
        return _pre_auth_memory_limiter
    now = time.monotonic()
    with _pre_auth_lock:
        if now < _pre_auth_redis_retry_after:
            return _pre_auth_memory_limiter
        if _pre_auth_redis_limiter is None or _pre_auth_redis_uri != uri:
            try:
                opts: dict[str, float] = {}
                if uri.lower().startswith(("redis://", "rediss://", "redis+unix://")):
                    opts["socket_connect_timeout"] = 0.5
                    opts["socket_timeout"] = 0.5
                _pre_auth_redis_limiter = FixedWindowRateLimiter(storage_from_string(uri, **opts))
                _pre_auth_redis_uri = uri
            except Exception as exc:  # noqa: BLE001
                logger.debug("pre_auth_redis_init_failed error=%s", exc)
                _pre_auth_redis_retry_after = now + 30.0
                return _pre_auth_memory_limiter
        return _pre_auth_redis_limiter


def _pre_auth_op(op: str, limit_item, *keys: str) -> bool:
    import time

    global _pre_auth_redis_retry_after
    rl = _get_pre_auth_limiter()
    try:
        fn = rl.hit if op == "hit" else rl.test
        return bool(fn(limit_item, *keys))
    except Exception as exc:  # noqa: BLE001
        logger.debug("pre_auth_limiter_fallback op=%s error=%s", op, exc)
        with _pre_auth_lock:
            _pre_auth_redis_retry_after = time.monotonic() + 30.0
        fn = _pre_auth_memory_limiter.hit if op == "hit" else _pre_auth_memory_limiter.test
        return bool(fn(limit_item, *keys))


def allow_pre_auth_bearer(request: Request) -> bool:
    """Cheap per-IP check before expensive API-key DB lookup or JWKS fetch."""
    ip = get_remote_address(request) or "unknown"
    if not _pre_auth_op("test", _PRE_AUTH_AUTH_FAIL_LIMIT, f"preauth-fail:{ip}"):
        return False
    return _pre_auth_op("hit", _PRE_AUTH_BEARER_LIMIT, f"preauth-bearer:{ip}")


def record_failed_bearer_attempt(request: Request) -> None:
    """Charge per-IP failed-auth budget when a Bearer token fails verification."""
    ip = get_remote_address(request) or "unknown"
    _pre_auth_op("hit", _PRE_AUTH_AUTH_FAIL_LIMIT, f"preauth-fail:{ip}")


# Default: 60 requests/minute per authenticated principal (or per IP when
# unauthenticated) for decorated endpoints that rely on defaults.
# Individual endpoints can override with @limiter.limit("10/minute").
#
# Fail-open integration: when the Redis storage is unreachable, slowapi's
# auto-check middleware funnels storage exceptions (e.g. ConnectionError)
# into the rate-limit error handler, which would turn EVERY request into a
# 500 — including /health. Guard against that by falling back to in-memory
# counters (per-process, still rate-limited, auto-recovers when Redis
# returns) and swallowing any residual limiter errors as final safety net.
_storage_uri_value = _storage_uri()
_storage_options: dict[str, float] = (
    {"socket_connect_timeout": 0.5, "socket_timeout": 0.5}
    if _storage_uri_value
    and _storage_uri_value.lower().startswith(("redis://", "rediss://", "redis+unix://"))
    else {}
)
limiter = Limiter(
    key_func=_key_func,
    default_limits=["60/minute"],
    storage_uri=_storage_uri_value,
    # slowapi's type stub annotates storage_options as Dict[str, str], though limits accepts float timeouts.
    storage_options=_storage_options,  # type: ignore[arg-type]
    in_memory_fallback_enabled=True,
    swallow_errors=True,
)


def rate_limit_exceeded_handler(_request: Request, exc: Exception) -> Response:
    """Return a JSON 429 response when rate limit is hit.

    ``limiter`` enables ``in_memory_fallback_enabled=True`` and
    ``swallow_errors=True``, so backend storage errors normally fall back to
    in-memory counters or are swallowed before reaching this handler. The
    non-``RateLimitExceeded`` guard stays as a defensive fallback that emits a
    JSON 500 rather than crashing with ``AttributeError``.
    """
    if not isinstance(exc, RateLimitExceeded):
        logger.error("rate_limit_internal_error ip=%s exc=%r", get_remote_address(_request), exc)
        return JSONResponse(status_code=500, content={"detail": "Rate limit error"})
    logger.warning("rate_limit_exceeded ip=%s detail=%s", get_remote_address(_request), str(exc))
    detail = getattr(exc, "detail", str(exc))
    return JSONResponse(
        status_code=429,
        content={"detail": f"Rate limit exceeded: {detail}"},
        headers={"Retry-After": "60"},
    )
