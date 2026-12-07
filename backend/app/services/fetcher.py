"""Secure HTTP fetcher with SSRF re-validation on redirects and size limits."""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from app.config import get_settings
from app.security.ssrf import (
    PinnedIPTransport,
    SSRFError,
    resolve_and_validate,
    validate_url_for_fetch,
)

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 5

# Header names carrying credentials that must never be transmitted over plain HTTP.
CREDENTIAL_HEADER_NAMES = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "x-auth-token",
        "x-access-token",
        "api-key",
    }
)


def has_credential_headers(headers: dict[str, str] | None) -> bool:
    """Return True if *headers* includes any credential-bearing header name."""
    if not headers:
        return False
    return any(str(k).strip().lower() in CREDENTIAL_HEADER_NAMES for k in headers)


_MODE_ACCEPT_HEADERS: dict[str, str] = {
    "json_field": "application/json, */*;q=0.8",
    "rss_feed": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "site_links": "application/xml, text/xml, text/plain;q=0.9, */*;q=0.8",
}

# Markers that are effectively unique to Cloudflare's bot-protection pages.
_STRONG_CF_MARKERS = (
    "cf_chl_opt",
    "cf-chl-widget",
    "cf-turnstile",
    "cf-please-wait",
    "cf-challenge-running",
    "orchestrate/jsch/v1",
)

# Phrases that appear on Cloudflare challenge pages but could also occur on
# legitimate pages on their own; we require at least two before flagging.
_WEAK_CF_MARKERS = (
    "just a moment",
    "enable javascript and cookies",
    "verify you are human",
    "checking your browser",
)


def detect_bot_challenge(
    *,
    status_code: int | None,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> str | None:
    """Return a human-readable reason if a response looks like a bot challenge.

    Cloudflare "Verify you are human" / Turnstile interstitials are HTML pages
    that can be served with status 200 or 403.  Detecting them lets callers
    fail the run with a clear error instead of recording the challenge page as
    real content (which would produce garbage snapshots and false changes).
    """
    hdrs = headers or {}
    mitigated = (hdrs.get("cf-mitigated") or "").lower()
    if any(k in mitigated for k in ("challenge", "block")):
        return "Cloudflare challenge (cf-mitigated header)"

    low = (text or "").lower()
    for marker in _STRONG_CF_MARKERS:
        if marker in low:
            return f"bot challenge page (matched '{marker}')"

    weak_hits = [m for m in _WEAK_CF_MARKERS if m in low]
    if len(weak_hits) >= 2:
        return f"bot challenge page (matched {', '.join(weak_hits)})"

    return None


class FetchError(Exception):
    def __init__(self, code: str, message: str, *, http_status: int | None = None) -> None:
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(message)


def _check_total_deadline(deadline: float) -> None:
    if time.perf_counter() >= deadline:
        raise FetchError("read_timeout", "Response body exceeded the total fetch deadline")


@dataclass(frozen=True)
class FetchResult:
    final_url: str
    status_code: int
    content: bytes
    text: str
    content_type: str
    latency_ms: int
    # Set only when a page was fetched by the optional Context.dev fallback.
    # The pipeline consumes it verbatim instead of re-converting Markdown.
    provider_markdown: str | None = None


@contextmanager
def _pinned_stream(
    url: str,
    *,
    timeout: httpx.Timeout,
    headers: dict[str, str],
    method: str = "GET",
    content: str | bytes | None = None,
):
    """Stream ``url`` trying each validated IP in turn (SSRF-pinned).

    Raises SSRFError if the URL/host is blocked, FetchError if every IP fails
    to connect. Non-connect errors (HTTP status, read timeouts, TLS verify
    failures after connect) are returned/raised from the first IP that
    connects — they are not IP-specific.
    """
    ips = resolve_and_validate(url, resolve_dns=True)
    hostname = urlparse(url).hostname or ""
    last_exc: BaseException | None = None
    for ip in ips:
        transport = PinnedIPTransport(pinned_ip=ip, server_hostname=hostname)
        client = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            headers=headers,
        )
        with client:
            try:
                if hasattr(client, "stream"):
                    if content is not None:
                        with client.stream(
                            method, url, follow_redirects=False, content=content
                        ) as response:
                            yield response
                            return
                    with client.stream(method, url, follow_redirects=False) as response:
                        yield response
                        return
                if method == "GET" and content is None:
                    yield client.get(url, follow_redirects=False)
                elif content is not None:
                    yield client.request(method, url, follow_redirects=False, content=content)
                else:
                    yield client.request(method, url, follow_redirects=False)
                return
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
                logger.debug("pinned_connect_failed host=%s ip=%s error=%s", hostname, ip, exc)
                continue
            except httpx.TimeoutException as exc:
                raise FetchError("read_timeout", str(exc)) from exc
            except httpx.RequestError as exc:
                raise FetchError("internal_error", str(exc)) from exc
    # Every resolved IP refused/timed-out at connect time.
    if isinstance(last_exc, httpx.ConnectTimeout) or (
        last_exc is not None and "timed out" in str(last_exc).lower()
    ):
        raise FetchError(
            "connection_timeout", f"All {len(ips)} IPs for {hostname} timed out: {last_exc}"
        )
    raise FetchError(
        "connection_timeout", f"All {len(ips)} IPs for {hostname} unreachable: {last_exc}"
    )


def _pinned_get(url: str, *, timeout: httpx.Timeout, headers: dict[str, str]) -> httpx.Response:
    """GET ``url`` trying each validated IP in turn (SSRF-pinned)."""
    ips = resolve_and_validate(url, resolve_dns=True)
    hostname = urlparse(url).hostname or ""
    last_exc: BaseException | None = None
    for ip in ips:
        transport = PinnedIPTransport(pinned_ip=ip, server_hostname=hostname)
        client = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            headers=headers,
        )
        with client:
            try:
                return client.get(url, follow_redirects=False)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
                logger.debug("pinned_connect_failed host=%s ip=%s error=%s", hostname, ip, exc)
                continue
            except httpx.TimeoutException as exc:
                raise FetchError("read_timeout", str(exc)) from exc
            except httpx.RequestError as exc:
                raise FetchError("internal_error", str(exc)) from exc
    # Every resolved IP refused/timed-out at connect time.
    if isinstance(last_exc, httpx.ConnectTimeout) or (
        last_exc is not None and "timed out" in str(last_exc).lower()
    ):
        raise FetchError(
            "connection_timeout", f"All {len(ips)} IPs for {hostname} timed out: {last_exc}"
        )
    raise FetchError(
        "connection_timeout", f"All {len(ips)} IPs for {hostname} unreachable: {last_exc}"
    )


def bot_challenge_message(url: str, challenge: str, mode: str | None = None) -> str:
    """Explain a block without recommending an option the mode forbids."""
    from app.models.entities import PLAIN_HTTP_MODES

    if mode in PLAIN_HTTP_MODES:
        advice = (
            "This mode reads raw HTML over plain HTTP and cannot use browser "
            "rendering; try a different endpoint or remove the bot protection."
        )
    else:
        advice = (
            "The site requires a real browser session; try enabling "
            "'JavaScript rendering required' on this monitor, or monitor "
            "a different endpoint."
        )
    return f"Blocked while fetching {url}: {challenge}. {advice}"


def fetch_binary(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    extra_headers: dict[str, str] | None = None,
) -> FetchResult:
    """Fetch arbitrary bytes (images etc.) with the same SSRF protection as ``fetch_url``.

    Unlike ``fetch_url`` this does not reject binary content types (brand
    assets are images) and skips robots.txt.  Every redirect hop is re-validated
    against private/internal IPs and each hop's IP is pinned into the transport,
    so a first-hop redirect to ``169.254.169.254`` / ``127.0.0.1`` is blocked.
    """
    # Initial validation must go through the same SSRFError -> FetchError
    # conversion as every other hop: callers (branding) only catch FetchError,
    # and a raw SSRFError (e.g. first hop DNS failure) used to escape as a 500.
    try:
        current = validate_url_for_fetch(url, resolve_dns=True).url
    except SSRFError as exc:
        raise FetchError(exc.code, str(exc)) from exc
    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    headers = {"User-Agent": get_settings().http_user_agent}
    if extra_headers:
        headers.update(extra_headers)

    started = time.perf_counter()
    deadline = started + timeout_seconds
    redirects = 0

    while True:
        _check_total_deadline(deadline)
        # Resolve + validate + pin every hop (defeats DNS-rebinding / TOCTOU).
        # _pinned_stream tries each validated IP in turn, so one dead CDN PoP
        # cannot fail the whole fetch, and streams chunks before buffering.
        try:
            with _pinned_stream(current, timeout=timeout, headers=headers) as response:
                _check_total_deadline(deadline)
                if response.is_redirect:
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        raise FetchError("redirect_limit", f"Exceeded {MAX_REDIRECTS} redirects")
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError("invalid_url", "Redirect without Location header")
                    next_url = urljoin(current, location)
                    try:
                        current = validate_url_for_fetch(next_url, resolve_dns=True).url
                    except SSRFError as exc:
                        raise FetchError(exc.code, str(exc)) from exc
                    continue

                chunks: list[bytes] = []
                total = 0
                try:
                    for chunk in response.iter_bytes():
                        _check_total_deadline(deadline)
                        total += len(chunk)
                        if total > max_response_bytes:
                            raise FetchError(
                                "response_too_large",
                                f"Response size exceeds limit {max_response_bytes}",
                                http_status=response.status_code,
                            )
                        chunks.append(chunk)
                    _check_total_deadline(deadline)
                except httpx.TimeoutException as exc:
                    raise FetchError("read_timeout", str(exc)) from exc
                except httpx.RequestError as exc:
                    raise FetchError("internal_error", str(exc)) from exc

                return FetchResult(
                    final_url=current,
                    status_code=response.status_code,
                    content=b"".join(chunks),
                    text="",
                    content_type=response.headers.get("content-type", ""),
                    latency_ms=round((time.perf_counter() - started) * 1000),
                )
        except SSRFError as exc:
            raise FetchError(exc.code, str(exc)) from exc


def _origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, f"{host}:{port}")


def fetch_url(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    respect_robots: bool = True,
    mode: str | None = None,
    http_method: str = "GET",
    request_headers: dict[str, str] | None = None,
    request_body: str | None = None,
) -> FetchResult:
    settings = get_settings()
    user_agent = settings.http_user_agent
    # Same SSRFError -> FetchError conversion as fetch_binary: the initial hop
    # below is caller-facing and every caller catches FetchError, not SSRFError.
    try:
        current = validate_url_for_fetch(url, resolve_dns=True).url
    except SSRFError as exc:
        raise FetchError(exc.code, str(exc)) from exc

    active_method = (http_method or "GET").strip().upper()
    if active_method not in {"GET", "POST"}:
        raise FetchError("invalid_request", f"Unsupported HTTP method: {active_method}")
    active_body: str | None = request_body if active_method == "POST" else None

    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    headers = {"User-Agent": user_agent}
    accept_header = _MODE_ACCEPT_HEADERS.get(mode or "")
    if accept_header:
        headers["Accept"] = accept_header
    custom_keys: set[str] = set()
    auto_content_type = False
    if request_headers:
        for k, v in request_headers.items():
            lower_k = k.lower()
            for existing_k in [ek for ek in headers if ek.lower() == lower_k]:
                if existing_k != k:
                    headers.pop(existing_k, None)
                    custom_keys.discard(existing_k)
            headers[k] = v
            custom_keys.add(k)
    if current.lower().startswith("http://") and any(
        ck.lower() in CREDENTIAL_HEADER_NAMES for ck in custom_keys
    ):
        raise FetchError(
            "insecure_transport",
            "Refusing to send credential headers over plain HTTP",
        )
    if active_method == "POST" and active_body is not None:
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
            auto_content_type = True
    # respect_robots is kept in the signature for compatibility; previously it
    # performed a soft-skip GET /robots.txt on every check without blocking.
    _ = respect_robots

    started = time.perf_counter()
    deadline = started + timeout_seconds
    redirects = 0

    while True:
        _check_total_deadline(deadline)
        # Resolve + validate + pin every hop (defeats DNS-rebinding / TOCTOU).
        # _pinned_stream tries each validated IP in turn and enforces
        # max_response_bytes while streaming before buffering the body.
        try:
            stream_ctx = (
                _pinned_stream(current, timeout=timeout, headers=headers)
                if active_method == "GET" and active_body is None
                else _pinned_stream(
                    current,
                    timeout=timeout,
                    headers=headers,
                    method=active_method,
                    content=active_body,
                )
            )
            with stream_ctx as response:
                _check_total_deadline(deadline)
                if response.is_redirect:
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        raise FetchError("redirect_limit", f"Exceeded {MAX_REDIRECTS} redirects")
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError("invalid_url", "Redirect without Location header")
                    prev_origin = _origin(current)
                    next_url = urljoin(current, location)
                    # Re-validate every hop (SSRF + DNS); pin happens next iteration.
                    try:
                        current = validate_url_for_fetch(next_url, resolve_dns=True).url
                    except SSRFError as exc:
                        raise FetchError(exc.code, str(exc)) from exc
                    if response.status_code in (301, 302, 303) and active_method == "POST":
                        active_method = "GET"
                        active_body = None
                        if auto_content_type:
                            headers.pop("Content-Type", None)
                    if _origin(current) != prev_origin:
                        if active_method == "POST":
                            raise FetchError(
                                "redirect_blocked",
                                "Refusing cross-origin redirect that would forward a POST body",
                                http_status=response.status_code,
                            )
                        for ck in list(custom_keys):
                            headers.pop(ck, None)
                        custom_keys.clear()
                    continue

                content_type = response.headers.get("content-type", "")
                # Allow common text/html and text/* for MVP
                if content_type and not any(
                    t in content_type.lower()
                    for t in ("text/", "html", "xml", "json", "javascript", "application/xhtml")
                ):
                    # Soft allow empty content-type and application/octet-stream (may be mislabelled HTML);
                    # sniff HTML after buffering content. Hard block obvious binary types only.
                    if any(
                        t in content_type.lower() for t in ("image/", "video/", "audio/", "pdf")
                    ):
                        raise FetchError(
                            "unsupported_content_type",
                            f"Unsupported content type: {content_type}",
                            http_status=response.status_code,
                        )

                # Stream the body, enforcing the size limit BEFORE buffering it all.
                chunks: list[bytes] = []
                total = 0
                try:
                    for chunk in response.iter_bytes():
                        _check_total_deadline(deadline)
                        total += len(chunk)
                        if total > max_response_bytes:
                            raise FetchError(
                                "response_too_large",
                                f"Response size exceeds limit {max_response_bytes}",
                                http_status=response.status_code,
                            )
                        chunks.append(chunk)
                    _check_total_deadline(deadline)
                except httpx.TimeoutException as exc:
                    raise FetchError("read_timeout", str(exc)) from exc
                except httpx.RequestError as exc:
                    raise FetchError("internal_error", str(exc)) from exc

                content = b"".join(chunks)
                encoding = response.encoding or "utf-8"
                try:
                    text = content.decode(encoding, errors="replace")
                except (LookupError, TypeError):
                    text = content.decode("utf-8", errors="replace")

                latency_ms = round((time.perf_counter() - started) * 1000)
                resp_status = response.status_code
                challenge = detect_bot_challenge(
                    status_code=resp_status,
                    headers=dict(response.headers),
                    text=text,
                )
                break
        except SSRFError as exc:
            raise FetchError(exc.code, str(exc)) from exc

    if challenge:
        raise FetchError(
            "bot_challenge",
            bot_challenge_message(url, challenge, mode),
            http_status=resp_status,
        )
    return FetchResult(
        final_url=current,
        status_code=resp_status,
        content=content,
        text=text,
        content_type=content_type,
        latency_ms=latency_ms,
    )
