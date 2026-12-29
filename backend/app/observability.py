"""Optional error tracking (Sentry) for the API process.

``SENTRY_DSN`` has been a documented setting for a while but nothing read it,
so a production deploy shipped with no error tracking at all. This wires it up
without making the SDK a hard requirement: with no DSN (the default) or no
installed package, the function is a no-op.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.config import Settings

logger = logging.getLogger(__name__)

# Headers that carry credentials. They are scrubbed before an event leaves the
# process so a captured request cannot leak an API key, JWT or internal token.
_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-internal-token",
        "cookie",
        "set-cookie",
        "x-api-key",
    }
)
_PATH_TOKEN_RE = re.compile(r"(/(?:public/share|invites)/)[^/?#]+")


def _scrub_url(url: str) -> str:
    without_query = re.split(r"[?#]", url, maxsplit=1)[0]
    return _PATH_TOKEN_RE.sub(r"\1[Filtered]", without_query)


def _scrub_headers(headers: dict[Any, Any]) -> dict[Any, Any]:
    return {
        key: ("[Filtered]" if isinstance(key, str) and key.lower() in _SENSITIVE_HEADERS else value)
        for key, value in headers.items()
    }


def _scrub_breadcrumb(crumb: Any) -> None:
    if not isinstance(crumb, dict):
        return
    data = crumb.get("data")
    if isinstance(data, dict):
        for key, value in list(data.items()):
            low = key.lower() if isinstance(key, str) else ""
            if low in _SENSITIVE_HEADERS:
                data[key] = "[Filtered]"
            elif low in ("url", "http.url") and isinstance(value, str):
                data[key] = _scrub_url(value)
            elif low == "headers" and isinstance(value, dict):
                data[key] = _scrub_headers(value)
    if isinstance(crumb.get("message"), str):
        crumb["message"] = _PATH_TOKEN_RE.sub(r"\1[Filtered]", crumb["message"])


def scrub_event(event: Any, _hint: Any = None) -> Any:
    """Sentry ``before_send`` hook: drop credential headers, cookies, tokens, and bodies."""
    request = event.get("request")
    if isinstance(request, dict):
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = _scrub_headers(headers)
        request.pop("cookies", None)
        if request.get("query_string"):
            request["query_string"] = "[Filtered]"
        if request.get("data") is not None:
            request["data"] = "[Filtered]"
        if isinstance(request.get("url"), str):
            request["url"] = _scrub_url(request["url"])
    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, dict):
        for crumb in breadcrumbs.get("values") or ():
            _scrub_breadcrumb(crumb)
    elif isinstance(breadcrumbs, list):
        for crumb in breadcrumbs:
            _scrub_breadcrumb(crumb)
    return event


def init_error_tracking(settings: Settings) -> bool:
    """Initialise Sentry when ``SENTRY_DSN`` is set. Returns True when enabled."""
    dsn = (settings.sentry_dsn or "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed; error tracking is off")
        return False
    environment = settings.resolved_env
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        send_default_pii=False,
        include_local_variables=False,
        before_send=scrub_event,
    )
    logger.info("sentry_enabled environment=%s", environment)
    return True
