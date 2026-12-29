"""Secure HTTP fetcher with SSRF re-validation on redirects and size limits."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from app.config import get_settings
from app.security.ssrf import (
    MAX_PINNED_CONNECT_IPS,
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
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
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
    # Set when the worker already attempted Context.dev product_price and fell
    # back locally so the pipeline does not call the paid provider a second time.
    price_provider_failed: bool = False


@contextmanager
def _pinned_stream(
    url: str,
    *,
    timeout: float | httpx.Timeout,
    headers: dict[str, str],
    method: str = "GET",
    content: str | bytes | None = None,
    deadline: float | None = None,
):
    """Stream ``url`` trying each validated IP in turn (SSRF-pinned).

    Raises SSRFError if the URL/host is blocked, FetchError if every IP fails
    to connect. Non-connect errors (HTTP status, read timeouts, TLS verify
    failures after connect) are returned/raised from the first IP that
    connects — they are not IP-specific.
    """
    hostname = urlparse(url).hostname or ""
    if isinstance(timeout, httpx.Timeout):
        budget = float(timeout.read or timeout.connect or 30.0)
        connect_cap = float(timeout.connect or 10.0)
    else:
        budget = float(timeout or 30.0)
        connect_cap = min(10.0, budget)
    stream_deadline = deadline if deadline is not None else time.perf_counter() + max(0.05, budget)
    if time.perf_counter() >= stream_deadline:
        raise FetchError("connection_timeout", f"Exceeded total deadline for {hostname}")
    ips = resolve_and_validate(url, resolve_dns=True)[:MAX_PINNED_CONNECT_IPS]
    if time.perf_counter() >= stream_deadline:
        raise FetchError("connection_timeout", f"Exceeded total deadline resolving {hostname}")
    last_exc: BaseException | None = None
    for ip in ips:
        remaining = stream_deadline - time.perf_counter()
        if remaining <= 0:
            last_exc = last_exc or httpx.ConnectTimeout(
                f"Exceeded total connection deadline for {hostname}"
            )
            break
        per_ip_timeout = httpx.Timeout(
            remaining,
            connect=min(connect_cap, remaining),
            read=remaining,
            write=remaining,
            pool=remaining,
        )
        transport = PinnedIPTransport(pinned_ip=ip, server_hostname=hostname)
        client = httpx.Client(
            transport=transport,
            timeout=per_ip_timeout,
            follow_redirects=False,
            headers=headers,
            trust_env=False,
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


def _origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, f"{host}:{port}")


def _decompress_bounded(
    raw: bytes, encoding: str, *, max_response_bytes: int, status_code: int
) -> bytes:
    """Decompress gzip/x-gzip/deflate without exceeding *max_response_bytes*."""
    import zlib

    enc = encoding.strip().lower()
    if enc in ("gzip", "x-gzip"):
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = decomp.decompress(raw, max_response_bytes + 1)
    elif enc == "deflate":
        try:
            decomp = zlib.decompressobj(zlib.MAX_WBITS)
            out = decomp.decompress(raw, max_response_bytes + 1)
        except zlib.error:
            decomp = zlib.decompressobj(-zlib.MAX_WBITS)
            out = decomp.decompress(raw, max_response_bytes + 1)
    else:
        raise FetchError(
            "unsupported_content_type",
            f"Unsupported Content-Encoding: {encoding}",
            http_status=status_code,
        )
    if len(out) > max_response_bytes or decomp.unconsumed_tail:
        raise FetchError(
            "response_too_large",
            f"Decompressed response size exceeds limit {max_response_bytes}",
            http_status=status_code,
        )
    tail = decomp.flush()
    if len(out) + len(tail) > max_response_bytes:
        raise FetchError(
            "response_too_large",
            f"Decompressed response size exceeds limit {max_response_bytes}",
            http_status=status_code,
        )
    return out + tail


def _default_accept_encoding(headers: dict[str, str]) -> None:
    if not any(k.strip().lower() == "accept-encoding" for k in headers):
        headers["Accept-Encoding"] = "identity"


def _stream_pinned_with_redirects(
    current: str,
    *,
    timeout: httpx.Timeout,
    headers: dict[str, str],
    max_response_bytes: int,
    started: float,
    deadline: float,
    active_method: str = "GET",
    active_body: str | None = None,
    custom_keys: set[str] | None = None,
    auto_content_type: bool = False,
    reject_binary_content_type: bool = False,
    redirect_validator: Callable[[str], bool] | None = None,
) -> tuple[str, int, dict[str, str], str, str | None, bytes, int]:
    """Stream *current* through ``_pinned_stream`` with SSRF-validated redirects.

    ``redirect_validator``, when given, is consulted with each redirect
    target *before* that hop is requested; returning False blocks the hop.
    Callers with a stricter policy than SSRF validation (e.g. standard
    ports only for cross-origin visual assets) use it so an intermediate
    hop cannot smuggle the fetch somewhere the final-URL check would
    only catch after the request was already made.
    """
    redirects = 0
    connect_cap = (
        float(timeout.connect or 10.0)
        if isinstance(timeout, httpx.Timeout)
        else min(10.0, float(timeout or 10.0))
    )
    while True:
        _check_total_deadline(deadline)
        remaining = max(0.05, deadline - time.perf_counter())
        attempt_timeout = httpx.Timeout(
            remaining,
            connect=min(connect_cap, remaining),
            read=remaining,
            write=remaining,
            pool=remaining,
        )
        try:
            import inspect

            stream_kwargs: dict[str, object] = {}
            if "deadline" in inspect.signature(_pinned_stream).parameters:
                stream_kwargs["deadline"] = deadline
            if active_method != "GET" or active_body is not None:
                stream_kwargs["method"] = active_method
                stream_kwargs["content"] = active_body
            stream_ctx = _pinned_stream(
                current,
                timeout=attempt_timeout,
                headers=headers,
                **stream_kwargs,  # type: ignore[arg-type]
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
                    try:
                        current = validate_url_for_fetch(next_url, resolve_dns=True).url
                    except SSRFError as exc:
                        raise FetchError(exc.code, str(exc)) from exc
                    if redirect_validator is not None and not redirect_validator(current):
                        raise FetchError(
                            "redirect_blocked",
                            f"Redirect target blocked by caller policy: {current}",
                            http_status=response.status_code,
                        )
                    if response.status_code in (301, 302, 303) and active_method == "POST":
                        active_method = "GET"
                        active_body = None
                        if auto_content_type:
                            headers.pop("Content-Type", None)
                    if custom_keys is not None and _origin(current) != prev_origin:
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
                if (
                    reject_binary_content_type
                    and content_type
                    and not any(
                        t in content_type.lower()
                        for t in ("text/", "html", "xml", "json", "javascript", "application/xhtml")
                    )
                ):
                    if any(
                        t in content_type.lower() for t in ("image/", "video/", "audio/", "pdf")
                    ):
                        raise FetchError(
                            "unsupported_content_type",
                            f"Unsupported content type: {content_type}",
                            http_status=response.status_code,
                        )

                cl = response.headers.get("content-length")
                if (
                    cl
                    and cl.strip().isascii()
                    and cl.strip().isdigit()
                    and int(cl.strip()) > max_response_bytes
                ):
                    raise FetchError(
                        "response_too_large",
                        f"Response size exceeds limit {max_response_bytes}",
                        http_status=response.status_code,
                    )
                content_encoding = (response.headers.get("content-encoding") or "").strip().lower()
                use_raw = content_encoding not in ("", "identity")
                chunks: list[bytes] = []
                total = 0
                try:
                    iterator = response.iter_raw() if use_raw else response.iter_bytes()
                    for chunk in iterator:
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

                body = b"".join(chunks)
                if use_raw:
                    try:
                        body = _decompress_bounded(
                            body,
                            content_encoding,
                            max_response_bytes=max_response_bytes,
                            status_code=response.status_code,
                        )
                    except FetchError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        raise FetchError(
                            "internal_error",
                            f"Failed to decode {content_encoding} response: {exc}",
                            http_status=response.status_code,
                        ) from exc

                latency_ms = round((time.perf_counter() - started) * 1000)
                return (
                    current,
                    response.status_code,
                    dict(response.headers),
                    content_type,
                    response.encoding,
                    body,
                    latency_ms,
                )
        except SSRFError as exc:
            raise FetchError(exc.code, str(exc)) from exc


def fetch_binary(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    extra_headers: dict[str, str] | None = None,
    redirect_validator: Callable[[str], bool] | None = None,
) -> FetchResult:
    """Fetch arbitrary bytes (images etc.) with the same SSRF protection as ``fetch_url``."""
    try:
        current = validate_url_for_fetch(url, resolve_dns=True).url
    except SSRFError as exc:
        raise FetchError(exc.code, str(exc)) from exc
    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    headers = {"User-Agent": get_settings().http_user_agent}
    if extra_headers:
        headers.update(extra_headers)
    _default_accept_encoding(headers)
    started = time.perf_counter()
    final_url, resp_status, _hdrs, content_type, _enc, content, latency_ms = (
        _stream_pinned_with_redirects(
            current,
            timeout=timeout,
            headers=headers,
            max_response_bytes=max_response_bytes,
            started=started,
            deadline=started + timeout_seconds,
            redirect_validator=redirect_validator,
        )
    )
    return FetchResult(
        final_url=final_url,
        status_code=resp_status,
        content=content,
        text="",
        content_type=content_type,
        latency_ms=latency_ms,
    )


def fetch_url(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    mode: str | None = None,
    http_method: str = "GET",
    request_headers: dict[str, str] | None = None,
    request_body: str | None = None,
) -> FetchResult:
    settings = get_settings()
    try:
        current = validate_url_for_fetch(url, resolve_dns=True).url
    except SSRFError as exc:
        raise FetchError(exc.code, str(exc)) from exc

    active_method = (http_method or "GET").strip().upper()
    if active_method not in {"GET", "POST"}:
        raise FetchError("invalid_request", f"Unsupported HTTP method: {active_method}")
    active_body: str | None = request_body if active_method == "POST" else None

    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    headers = {"User-Agent": settings.http_user_agent}
    accept_header = _MODE_ACCEPT_HEADERS.get(mode or "")
    if accept_header:
        headers["Accept"] = accept_header
    custom_keys: set[str] = set()
    auto_content_type = False
    _FORBIDDEN_HEADERS = frozenset(
        {
            "host",
            "content-length",
            "transfer-encoding",
            "connection",
            "upgrade",
            "te",
            "trailer",
            "keep-alive",
            "proxy-authorization",
            "proxy-connection",
        }
    )

    def _validate_extra_header(name: str, val: str) -> None:
        if any(ch in name for ch in ("\r", "\n", "\x00")) or any(
            ch in val for ch in ("\r", "\n", "\x00")
        ):
            raise FetchError("invalid_request", f"Invalid control character in header {name!r}")
        if name.strip().lower() in _FORBIDDEN_HEADERS:
            raise FetchError("invalid_request", f"Forbidden request header: {name}")

    if request_headers:
        for k, v in request_headers.items():
            _validate_extra_header(k, v)
            lower_k = k.lower()
            for existing_k in [ek for ek in headers if ek.lower() == lower_k]:
                if existing_k != k:
                    headers.pop(existing_k, None)
                    custom_keys.discard(existing_k)
            headers[k] = v
            custom_keys.add(k)
    if current.lower().startswith("http://") and any(
        ck.strip().lower() in CREDENTIAL_HEADER_NAMES for ck in custom_keys
    ):
        raise FetchError(
            "insecure_transport",
            "Refusing to send credential headers over plain HTTP",
        )
    _default_accept_encoding(headers)
    if active_method == "POST" and active_body is not None:
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
            auto_content_type = True

    started = time.perf_counter()
    final_url, resp_status, resp_headers, content_type, enc, content, latency_ms = (
        _stream_pinned_with_redirects(
            current,
            timeout=timeout,
            headers=headers,
            max_response_bytes=max_response_bytes,
            started=started,
            deadline=started + timeout_seconds,
            active_method=active_method,
            active_body=active_body,
            custom_keys=custom_keys,
            auto_content_type=auto_content_type,
            reject_binary_content_type=True,
        )
    )
    encoding = enc or "utf-8"
    try:
        text = content.decode(encoding, errors="replace")
    except (LookupError, TypeError):
        text = content.decode("utf-8", errors="replace")

    challenge = detect_bot_challenge(
        status_code=resp_status,
        headers=resp_headers,
        text=text,
    )
    if challenge:
        raise FetchError(
            "bot_challenge",
            bot_challenge_message(url, challenge, mode),
            http_status=resp_status,
        )
    return FetchResult(
        final_url=final_url,
        status_code=resp_status,
        content=content,
        text=text,
        content_type=content_type,
        latency_ms=latency_ms,
    )
