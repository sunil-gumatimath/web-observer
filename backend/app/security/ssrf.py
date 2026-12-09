"""SSRF protection for user-supplied URLs.

Phase 1 core control: validate scheme, credentials, and resolved IPs before fetch.
Full redirect re-validation lives in the fetcher.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx


class SSRFError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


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
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
        return True
    if ip.is_unspecified:
        return True
    for network in _BLOCKED_NETWORKS:
        try:
            if ip in network:
                return True
        except TypeError:
            continue
    # Cloud metadata IPv4
    if str(ip) == "169.254.169.254":
        return True
    return False


def validate_url_for_fetch(url: str, *, resolve_dns: bool = True) -> ValidatedURL:
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise SSRFError("invalid_url", "Only http and https URLs are allowed")

    if parsed.username is not None or parsed.password is not None:
        raise SSRFError("invalid_url", "URLs with embedded credentials are not allowed")

    hostname = parsed.hostname
    if not hostname:
        raise SSRFError("invalid_url", "URL must include a hostname")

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
            infos = socket.getaddrinfo(hostname, parsed.port or 0, type=socket.SOCK_STREAM)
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
        # Preserve the original Host header (with port when non-default).
        if not any(k.lower() == b"host" for k, _ in request.headers.raw):
            port = original.port
            raw_host = original.host
            formatted_host = (
                f"[{raw_host}]" if ":" in raw_host and not raw_host.startswith("[") else raw_host
            )
            if port is not None and port not in (80, 443):
                host_value = f"{formatted_host}:{port}"
            else:
                host_value = formatted_host
            request.headers["Host"] = host_value
        # Preserve correct TLS SNI / certificate verification hostname.
        request.extensions = dict(request.extensions)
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


def pinned_post(
    url: str,
    *,
    payload: dict,
    headers: dict | None = None,
    timeout: float = 30.0,
    retry_exceptions: tuple[type[Exception], ...] = (httpx.TimeoutException, httpx.TransportError),
) -> httpx.Response:
    """POST JSON to a validated, IP-pinned public URL without following redirects."""
    hostname = urlparse(url).hostname
    if hostname is None:
        raise ValueError("Target URL must include a hostname")
    resolved_ips = resolve_and_validate(url)
    last_exc: Exception | None = None
    for ip in resolved_ips:
        try:
            transport = PinnedIPTransport(pinned_ip=ip, server_hostname=hostname)
            with httpx.Client(
                transport=transport,
                timeout=timeout,
                follow_redirects=False,
            ) as client:
                return client.post(url, headers=headers, json=payload)
        except retry_exceptions as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Target resolved no usable public addresses")
