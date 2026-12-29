"""SSRF protection for user-supplied URLs.

Phase 1 core control: validate scheme, credentials, and resolved IPs before fetch.
Full redirect re-validation lives in the fetcher.
"""

from __future__ import annotations

import ipaddress
import socket
import time
import zlib
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

MAX_PINNED_CONNECT_IPS = 4
DEFAULT_PINNED_POST_MAX_BYTES = 2_000_000


class SSRFError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class _ResponseTooLarge(httpx.ReadError):
    """Raised when a streaming response exceeds ``max_response_bytes``."""


_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::ffff:0:0/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]

_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata.google.internal",
    "metadata",
}


@dataclass(frozen=True)
class ValidatedURL:
    url: str
    hostname: str
    resolved_ips: list[str]


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
        or ip.is_multicast
        or ip.is_reserved
    ):
        return True
    if ip.is_unspecified:
        return True
    for network in _BLOCKED_NETWORKS:
        try:
            if ip in network:
                return True
        except TypeError:
            continue
    return False


def validate_url_for_fetch(url: str, *, resolve_dns: bool = True) -> ValidatedURL:
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise SSRFError("invalid_url", f"Invalid URL: {exc}") from exc

    if parsed.scheme not in ("http", "https"):
        raise SSRFError("invalid_url", "Only http and https URLs are allowed")

    if parsed.username is not None or parsed.password is not None:
        raise SSRFError("invalid_url", "URLs with embedded credentials are not allowed")

    hostname = parsed.hostname
    if not hostname:
        raise SSRFError("invalid_url", "URL must include a hostname")

    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise SSRFError("invalid_url", f"Invalid URL port: {exc}") from exc

    host_lower = hostname.lower().rstrip(".")
    if host_lower in _BLOCKED_HOSTNAMES or host_lower.endswith(".localhost"):
        raise SSRFError("blocked_address", f"Hostname not allowed: {hostname}")

    # Literal IP in hostname
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise SSRFError("blocked_address", f"IP address not allowed: {hostname}")
        return ValidatedURL(url=url, hostname=hostname, resolved_ips=[str(literal_ip)])

    resolved_ips: list[str] = []
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, parsed_port or 0, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SSRFError("dns_error", f"DNS resolution failed for {hostname}") from exc

        for info in infos:
            # sockaddr[0] is typed str | int; for AF_INET/AF_INET6 it is always str.
            ip_str = str(info[4][0])
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                raise SSRFError("dns_error", f"Invalid resolved IP: {ip_str}") from exc
            if _is_blocked_ip(ip):
                raise SSRFError("blocked_address", f"Resolved IP not allowed: {ip_str}")
            if ip_str not in resolved_ips:
                resolved_ips.append(ip_str)

        if not resolved_ips:
            raise SSRFError("dns_error", f"No addresses resolved for {hostname}")

    return ValidatedURL(url=url, hostname=hostname, resolved_ips=resolved_ips)


def chromium_sandbox_enabled() -> bool:
    """Return whether Chromium should run with its OS sandbox enabled.

    Playwright defaults ``chromium_sandbox`` to False (injecting
    ``--no-sandbox`` unless ``chromium_sandbox=True`` is explicitly passed).
    Keep the sandbox enabled by default and only disable it when
    ``WEB_OBSERVER_CHROMIUM_NO_SANDBOX=true`` is set for container runtimes
    that forbid user namespaces.
    """
    import os

    flag = os.environ.get("WEB_OBSERVER_CHROMIUM_NO_SANDBOX", "").strip().lower()
    return flag not in ("1", "true", "yes")


def browser_host_resolver_arg(validated: ValidatedURL) -> str:
    """Pin Chromium's DNS lookup to the already-validated address.

    Browser request interception happens before the connection, but Chromium
    otherwise performs its own DNS lookup after validation. A host-resolver
    rule removes that DNS-rebinding window. Browser route handlers must also
    restrict navigation and subresources to ``validated.hostname``.
    """
    if not validated.resolved_ips:
        raise SSRFError("dns_error", f"No validated addresses for {validated.hostname}")
    ip = validated.resolved_ips[0]
    hostname = validated.hostname.lower().rstrip(".")
    return f"--host-resolver-rules=MAP {hostname} {ip},MAP * ~NOTFOUND"


def is_same_browser_host(url: str, hostname: str) -> bool:
    """Allow browser requests only to the hostname pinned for this page."""
    request_hostname = urlparse(url).hostname
    return bool(
        request_hostname and request_hostname.lower().rstrip(".") == hostname.lower().rstrip(".")
    )


def is_same_browser_origin(
    url: str, pinned_url: str, *, allow_websocket_schemes: bool = False
) -> bool:
    """Return True iff *url* matches the pinned origin's scheme, host, and port."""
    try:
        req = urlparse(url)
        pin = urlparse(pinned_url)
        req_port = req.port
        pin_port = pin.port
    except ValueError:
        return False

    if req.username is not None or req.password is not None:
        return False

    pin_scheme = pin.scheme.lower()
    req_scheme = req.scheme.lower()
    if pin_scheme not in ("http", "https"):
        return False
    if allow_websocket_schemes:
        expected_scheme = "wss" if pin_scheme == "https" else "ws"
        if req_scheme != expected_scheme:
            return False
    elif req_scheme != pin_scheme:
        return False

    req_host = (req.hostname or "").lower().rstrip(".")
    pin_host = (pin.hostname or "").lower().rstrip(".")
    if not req_host or not pin_host or req_host != pin_host:
        return False

    def _effective_port(scheme: str, explicit_port: int | None) -> int:
        if explicit_port is not None:
            return explicit_port
        return 443 if scheme in ("https", "wss") else 80

    return _effective_port(req_scheme, req_port) == _effective_port(pin_scheme, pin_port)


def validate_ip_address(ip_str: str) -> None:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise SSRFError("blocked_address", f"Invalid IP: {ip_str}") from exc
    if _is_blocked_ip(ip):
        raise SSRFError("blocked_address", f"IP address not allowed: {ip_str}")


def resolve_and_validate(url: str, *, resolve_dns: bool = True) -> list[str]:
    """Validate ``url`` and return the list of validated (non-blocked) IPs.

    This reuses :func:`validate_url_for_fetch` so scheme/credential/hostname
    checks and per-IP blocklist checks stay in one place. The returned IPs are
    intended to be pinned at connect time to defeat DNS-rebinding / TOCTOU.
    Raises :class:`SSRFError` on any block or resolution failure.
    """
    validated = validate_url_for_fetch(url, resolve_dns=resolve_dns)
    if not validated.resolved_ips:
        raise SSRFError("dns_error", f"No addresses resolved for {validated.hostname}")
    return list(validated.resolved_ips)


class PinnedIPTransport(httpx.HTTPTransport):
    """httpx transport that connects to a pre-validated, pinned IP.

    The TCP connection is made to ``pinned_ip`` (the URL host is rewritten to
    the IP) while the original ``Host`` header and TLS SNI/cert-verification
    hostname are preserved. This closes the DNS-rebinding window between SSRF
    validation and the actual connect, because httpx never re-resolves the
    hostname independently.
    """

    def __init__(self, *, pinned_ip: str, server_hostname: str, **kwargs) -> None:
        self._pinned_ip = pinned_ip
        self._server_hostname = server_hostname
        if "verify" not in kwargs:
            from app.security.ssl_context import get_ssl_context

            kwargs["verify"] = get_ssl_context()
        super().__init__(**kwargs)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        original = request.url
        original_extensions = request.extensions
        added_host = False
        # Preserve the original Host header (with port when non-default for scheme).
        if not any(k.lower() == b"host" for k, _ in request.headers.raw):
            port = original.port
            raw_host = original.host
            formatted_host = (
                f"[{raw_host}]" if ":" in raw_host and not raw_host.startswith("[") else raw_host
            )
            default_port = (
                443 if original.scheme == "https" else 80 if original.scheme == "http" else None
            )
            if port is not None and port != default_port:
                host_value = f"{formatted_host}:{port}"
            else:
                host_value = formatted_host
            request.headers["Host"] = host_value
            added_host = True
        # Preserve correct TLS SNI / certificate verification hostname.
        request.extensions = dict(original_extensions)
        request.extensions.setdefault("sni_hostname", self._server_hostname)
        # Pin the actual TCP target to the validated IP (bracket IPv6 literals explicitly).
        pinned_host = (
            f"[{self._pinned_ip}]"
            if ":" in self._pinned_ip and not self._pinned_ip.startswith("[")
            else self._pinned_ip
        )
        request.url = original.copy_with(host=pinned_host)
        try:
            return super().handle_request(request)
        finally:
            request.url = original
            request.extensions = original_extensions
            if added_host:
                request.headers.pop("host", None)


def _read_bounded_stream_response(
    resp: httpx.Response,
    *,
    deadline: float,
    max_response_bytes: int,
    truncate_on_limit: bool,
) -> httpx.Response:
    """Read a streaming response up to *max_response_bytes* before *deadline*."""
    chunks: list[bytes] = []
    total = 0
    encoding = ""
    if hasattr(resp.headers, "get"):
        encoding = str(resp.headers.get("content-encoding") or "").strip().lower()

    use_raw_decompress = (
        bool(encoding)
        and encoding != "identity"
        and hasattr(resp, "iter_raw")
        and not getattr(resp, "is_stream_consumed", False)
    )
    if use_raw_decompress:
        if encoding in ("gzip", "x-gzip"):
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding == "deflate":
            decompressor = zlib.decompressobj()
        else:
            raise _ResponseTooLarge(
                f"Unsupported Content-Encoding: {encoding}",
                request=resp.request,
            )
        raw_total = 0
        max_raw_bytes = max(max_response_bytes * 2, 4096)
        try:
            for raw_chunk in resp.iter_raw():
                if time.perf_counter() >= deadline:
                    raise httpx.ReadTimeout(
                        "Response body exceeded total deadline", request=resp.request
                    )
                raw_total += len(raw_chunk)
                if raw_total > max_raw_bytes and not truncate_on_limit:
                    raise _ResponseTooLarge(
                        f"Compressed response body exceeded {max_raw_bytes} bytes",
                        request=resp.request,
                    )
                remaining = max_response_bytes - total
                decoded = decompressor.decompress(raw_chunk, remaining + 1)
                if len(decoded) > remaining or decompressor.unconsumed_tail:
                    if truncate_on_limit:
                        if remaining > 0:
                            chunks.append(decoded[:remaining])
                        break
                    raise _ResponseTooLarge(
                        f"Response body exceeded {max_response_bytes} bytes",
                        request=resp.request,
                    )
                chunks.append(decoded)
                total += len(decoded)
                if raw_total > max_raw_bytes and truncate_on_limit:
                    break
            else:
                tail = decompressor.flush()
                if total + len(tail) > max_response_bytes:
                    if truncate_on_limit:
                        remaining = max_response_bytes - total
                        if remaining > 0:
                            chunks.append(tail[:remaining])
                    else:
                        raise _ResponseTooLarge(
                            f"Response body exceeded {max_response_bytes} bytes",
                            request=resp.request,
                        )
                else:
                    chunks.append(tail)
        except zlib.error as exc:
            raise httpx.ReadError(
                f"Invalid compressed response: {exc}",
                request=resp.request,
            ) from exc
    else:
        for chunk in resp.iter_bytes():
            if time.perf_counter() >= deadline:
                raise httpx.ReadTimeout(
                    "Response body exceeded total deadline", request=resp.request
                )
            if total + len(chunk) > max_response_bytes:
                if truncate_on_limit:
                    remaining_bytes = max_response_bytes - total
                    if remaining_bytes > 0:
                        chunks.append(chunk[:remaining_bytes])
                    break
                raise _ResponseTooLarge(
                    f"Response body exceeded {max_response_bytes} bytes",
                    request=resp.request,
                )
            chunks.append(chunk)
            total += len(chunk)
    body = b"".join(chunks)
    # iter_bytes() yields already-decoded bytes; strip Content-Encoding and
    # Transfer-Encoding so httpx.Response does not attempt a second decode, and
    # set Content-Length to the decoded byte length.
    raw_headers = (
        resp.headers.raw
        if hasattr(resp.headers, "raw")
        else [
            (str(k).encode("latin-1"), str(v).encode("latin-1"))
            for k, v in dict(resp.headers).items()
        ]
    )
    clean_headers = [
        (k, v)
        for k, v in raw_headers
        if k.lower() not in (b"content-encoding", b"content-length", b"transfer-encoding")
    ]
    clean_headers.append((b"content-length", str(len(body)).encode("ascii")))
    return httpx.Response(
        status_code=resp.status_code,
        headers=clean_headers,
        content=body,
        request=resp.request,
    )


def pinned_post(
    url: str,
    *,
    payload: dict | None = None,
    content: bytes | str | None = None,
    headers: dict | None = None,
    timeout: float = 30.0,
    retry_exceptions: tuple[type[Exception], ...] = (httpx.ConnectError, httpx.ConnectTimeout),
    resolved_ips: list[str] | None = None,
    max_ips: int = MAX_PINNED_CONNECT_IPS,
    max_response_bytes: int = DEFAULT_PINNED_POST_MAX_BYTES,
    truncate_on_limit: bool = False,
    client_cls: type[httpx.Client] = httpx.Client,
) -> httpx.Response:
    """POST JSON or raw content to a validated, IP-pinned URL with bounded IPs/deadline/body."""
    hostname = urlparse(url).hostname
    if hostname is None:
        raise ValueError("Target URL must include a hostname")
    ips = list(resolved_ips) if resolved_ips is not None else resolve_and_validate(url)
    ips = ips[: max(1, max_ips)]
    deadline = time.perf_counter() + max(0.05, float(timeout))
    last_exc: Exception | None = None
    for ip in ips:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        attempt_timeout = httpx.Timeout(remaining, connect=min(10.0, remaining))
        try:
            transport = PinnedIPTransport(pinned_ip=ip, server_hostname=hostname)
            with client_cls(
                transport=transport,
                timeout=attempt_timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                req_headers = dict(headers) if headers else {}
                if not any(k.lower() == "accept-encoding" for k in req_headers):
                    req_headers["Accept-Encoding"] = "identity"
                req_kwargs: dict[str, object] = {"headers": req_headers}
                if content is not None:
                    req_kwargs["content"] = content
                else:
                    req_kwargs["json"] = payload
                if hasattr(client, "stream"):
                    with client.stream("POST", url, **req_kwargs) as resp:  # type: ignore[arg-type]
                        return _read_bounded_stream_response(
                            resp,
                            deadline=deadline,
                            max_response_bytes=max_response_bytes,
                            truncate_on_limit=truncate_on_limit,
                        )
                return client.post(url, **req_kwargs)  # type: ignore[arg-type]
        except _ResponseTooLarge:
            raise
        except retry_exceptions as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    if time.perf_counter() >= deadline:
        raise httpx.ConnectTimeout("Timed out within total request deadline")
    raise RuntimeError("Target resolved no usable public addresses")
