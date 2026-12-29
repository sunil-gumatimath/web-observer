"""Sitemap discovery for bulk monitor creation.

Given a website URL, locate and parse its sitemap(s) to extract the list of
page URLs worth monitoring. Reuses the SSRF-safe :func:`app.services.fetcher.fetch_url`
so outbound requests are validated and robots.txt is respected.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urldefrag, urlparse, urlsplit, urlunsplit

from app.config import get_settings
from app.services import context_dev
from app.services.fetcher import FetchError, fetch_url

logger = logging.getLogger(__name__)


class SitemapError(Exception):
    """Raised when sitemap discovery fails for a user-visible reason."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class _DiscoveryLimits:
    max_urls: int
    max_depth: int


def _strip_ns(tag: str) -> str:
    """Strip the sitemap XML namespace from an ElementTree tag."""
    return tag.split("}", 1)[1] if "}" in tag else tag


def _clean_page_url(raw: str) -> str:
    """Drop fragments *and* query strings so variants don't duplicate a page."""
    value = urldefrag(raw.strip()).url
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _local_urls(url: str) -> list[str]:
    """Candidate sitemap URLs to try for a given site, in priority order.

    A configured URL with a path (``https://example.com/blog/sitemap.xml``) is
    the user's explicit statement of where the sitemap lives, so it is probed
    before the well-known root locations. Rebuilding candidates from the host
    alone silently replaced a sub-site sitemap with the root one.
    """
    parsed = urlparse(url)
    host = f"{parsed.scheme}://{parsed.netloc}"
    candidates: list[str] = []
    if parsed.path and parsed.path != "/":
        configured = f"{host}{parsed.path}"
        if parsed.query:
            configured = f"{configured}?{parsed.query}"
        candidates.append(configured)
    candidates.append(f"{host}/sitemap.xml")
    candidates.append(f"{host}/sitemap_index.xml")
    # A configured /sitemap.xml already equals the first well-known location.
    unique: list[str] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def _read_sitemap_document(
    url: str,
    *,
    timeout_seconds: int,
    max_bytes: int,
    log_tag: str,
) -> tuple[str | None, list[str]] | None:
    """Fetch and parse one sitemap document.

    Returns ``(root_tag, locs)``, or ``None`` when the document could not be
    fetched or parsed. An unknown root tag is reported as-is; callers treat
    anything other than ``sitemapindex`` as a ``<urlset>``-like leaf.
    """
    try:
        text = _fetch_text(url, timeout_seconds=timeout_seconds, max_bytes=max_bytes)
    except SitemapError as exc:
        logger.debug("%s_failed loc=%s error=%s", log_tag, url, exc.code)
        return None
    try:
        return _parse_sitemap_xml_with_root(text)
    except SitemapError:
        return None


def _parse_sitemap_xml_with_root(text: str) -> tuple[str | None, list[str]]:
    lowered = (text or "").lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise SitemapError("invalid_xml", "Sitemap XML DTD/entity declarations are not allowed")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise SitemapError("invalid_xml", f"Could not parse sitemap XML: {exc}") from exc

    local = _strip_ns(root.tag)
    if local == "sitemapindex":
        parent_tags = ("sitemap",)
    elif local == "urlset":
        parent_tags = ("url",)
    else:
        parent_tags = ("url", "sitemap")

    urls: list[str] = []
    # Only accept <loc> directly inside <url> or <sitemap>; Google image/video
    # extensions (<image:loc>, <video:loc>) also strip to "loc" and must not
    # be treated as page URLs.
    for parent in root.iter():
        if _strip_ns(parent.tag) not in parent_tags:
            continue
        for child in parent:
            if _strip_ns(child.tag) == "loc" and child.text:
                urls.append(child.text.strip())
    if not urls:
        return local, []
    if local not in ("urlset", "sitemapindex"):
        logger.debug("sitemap_root_unexpected tag=%s", local)
    return local, urls


def parse_sitemap_xml(text: str) -> list[str]:
    """Parse sitemap XML text into a list of ``<loc>`` URLs.

    Handles both a flat ``<urlset>`` and a ``<sitemapindex>`` (returning the
    child sitemap URLs — recursion happens in :func:`discover_sitemap_urls`).
    Namespace-agnostic. Returns ``[]`` for empty or non-sitemap XML.
    """
    _local, urls = _parse_sitemap_xml_with_root(text)
    return urls


def _fetch_text(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
    try:
        result = fetch_url(
            url,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_bytes,
        )
    except FetchError as exc:
        raise SitemapError("fetch_failed", f"Failed to fetch {url}: {exc.message}") from exc
    if result.status_code >= 400:
        raise SitemapError("http_error", f"Fetching {url} returned HTTP {result.status_code}")
    return result.text


def _robots_sitemap_urls(url: str, *, timeout_seconds: int, max_bytes: int) -> list[str]:
    """Extract ``Sitemap:`` lines from the site's robots.txt, if present."""
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        text = _fetch_text(robots_url, timeout_seconds=timeout_seconds, max_bytes=max_bytes)
    except SitemapError:
        return []
    found: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("sitemap:"):
            loc = line.split(":", 1)[1].strip()
            if loc:
                found.append(loc)
    return found


# Bound discovery on scheduled/manual monitor checks so a large sitemapindex
# finishes well within run_http_check's 120s time_limit.
_MONITOR_TOTAL_TIMEOUT_SECONDS = 75.0
_MAX_CHILD_SITEMAPS = 20


def _same_origin(candidate: str, base_url: str) -> bool:
    try:
        c = urlparse(candidate)
        b = urlparse(base_url)
        c_port = c.port or (443 if c.scheme.lower() == "https" else 80)
        b_port = b.port or (443 if b.scheme.lower() == "https" else 80)
    except ValueError:
        return False
    return (
        c.scheme.lower() in ("http", "https")
        and (c.hostname or "").lower().rstrip(".") == (b.hostname or "").lower().rstrip(".")
        and c_port == b_port
    )


def discover_sitemap_urls(
    base_url: str,
    *,
    timeout_seconds: int | None = None,
    max_response_bytes: int | None = None,
    max_urls: int = 500,
    max_depth: int = 3,
    total_timeout_seconds: float | None = 60.0,
    _seen: set[str] | None = None,
) -> list[str]:
    """Discover page URLs from a site's sitemap.

    Tries the configured location first when the URL carries a path (e.g.
    ``/blog/sitemap.xml``), then ``/sitemap.xml`` and ``/sitemap_index.xml``,
    then falls back to ``Sitemap:`` entries in ``robots.txt``. Recurses through
    ``<sitemapindex>`` children (bounded by ``max_depth`` and optional
    ``total_timeout_seconds``). Returns de-duplicated, absolute URLs.
    Raises :class:`SitemapError` with code ``no_sitemap`` if no sitemap can be
    found or parsed, or ``sitemap_empty`` if every sitemap that could be read
    lists no pages.
    """
    settings = get_settings()
    timeout = timeout_seconds or settings.default_timeout_seconds
    max_bytes = max_response_bytes or settings.default_max_response_bytes
    limits = _DiscoveryLimits(max_urls=max_urls, max_depth=max_depth)
    seen = _seen if _seen is not None else set()
    deadline = (
        time.monotonic() + total_timeout_seconds
        if total_timeout_seconds is not None and total_timeout_seconds > 0
        else None
    )

    def _remaining_timeout() -> int | None:
        if deadline is None:
            return timeout
        remaining = deadline - time.monotonic()
        if remaining < 1:
            return None
        return min(timeout, int(remaining))

    # 1) Try the configured sitemap location (when it has a path) and the
    #    standard well-known ones.
    parsed_base = urlparse(base_url)
    has_configured_path = bool(parsed_base.path and parsed_base.path != "/")
    # An explicit non-root .xml URL (e.g. /blog/sitemap.xml) names a specific
    # sitemap file; if it errors or returns non-sitemap content, never silently
    # fall back to the root site's /sitemap.xml or robots.txt.
    explicit_xml_path = (
        has_configured_path
        and parsed_base.path.lower().endswith(".xml")
        and parsed_base.path not in ("/sitemap.xml", "/sitemap_index.xml")
    )
    candidate_locations = _local_urls(base_url)
    page_urls: list[str] = []
    child_sitemaps: list[tuple[str, int]] = []
    # Leaf <urlset> documents we actually fetched, and how many of them parsed
    # with zero <loc> entries. An all-empty set (with no failed child fetches)
    # is conclusive evidence the site emptied its sitemap; "every fetch failed"
    # or partial child failures must stay a no_sitemap failure rather than a
    # false "everything removed" alert.
    leaf_documents = 0
    empty_leaf_documents = 0
    empty_index_documents = 0
    failed_child_sitemaps = 0
    timed_out_children = False

    def _record_leaf(root_tag: str | None, locs: list[str]) -> None:
        nonlocal leaf_documents, empty_leaf_documents
        if locs:
            leaf_documents += 1
            page_urls.extend(locs)
        elif root_tag == "urlset":
            # Only a real <urlset> with no <loc> proves the inventory emptied.
            # A well-formed non-sitemap document (a feed or XHTML page served
            # at the configured URL) reads as "no sitemap", not "no pages".
            leaf_documents += 1
            empty_leaf_documents += 1

    def _file_document(doc: tuple[str | None, list[str]]) -> None:
        nonlocal empty_index_documents
        root_tag, locs = doc
        if root_tag == "sitemapindex":
            if locs:
                child_sitemaps.extend((child, 1) for child in locs)
            else:
                empty_index_documents += 1
            return
        _record_leaf(root_tag, locs)

    for idx, loc in enumerate(candidate_locations):
        req_timeout = _remaining_timeout()
        if req_timeout is None:
            break
        if loc in seen:
            continue
        seen.add(loc)
        doc = _read_sitemap_document(
            loc,
            timeout_seconds=req_timeout,
            max_bytes=max_bytes,
            log_tag="sitemap_location",
        )
        if doc is None:
            if explicit_xml_path and idx == 0:
                break
            continue
        _file_document(doc)
        # An explicit sitemap path (e.g. /blog/sitemap.xml) that returned a
        # real sitemap (<urlset> or <sitemapindex>, even if emptied) is
        # authoritative — never merge or fall back to root sitemaps.
        if (
            has_configured_path
            and idx == 0
            and (doc[0] in ("urlset", "sitemapindex") or explicit_xml_path)
        ):
            break

    # 2) Fall back to robots.txt Sitemap: directives if nothing found yet.
    if (
        not explicit_xml_path
        and not page_urls
        and not child_sitemaps
        and not empty_leaf_documents
        and not empty_index_documents
    ):
        robots_timeout = _remaining_timeout()
        robots_locs = (
            _robots_sitemap_urls(base_url, timeout_seconds=robots_timeout, max_bytes=max_bytes)
            if robots_timeout is not None
            else []
        )
        for sm in robots_locs[:_MAX_CHILD_SITEMAPS]:
            if not _same_origin(sm, base_url):
                continue
            req_timeout = _remaining_timeout()
            if req_timeout is None:
                timed_out_children = True
                break
            if sm in seen:
                continue
            seen.add(sm)
            doc = _read_sitemap_document(
                sm,
                timeout_seconds=req_timeout,
                max_bytes=max_bytes,
                log_tag="robots_sitemap",
            )
            if doc is None:
                continue
            _file_document(doc)

    # 3) Recurse into child sitemaps (sitemapindex), bounded by depth and budget.
    truncated_children = False
    if child_sitemaps:
        fetched_children = 0
        for child, child_depth in child_sitemaps:
            if not _same_origin(child, base_url):
                continue
            if fetched_children >= _MAX_CHILD_SITEMAPS:
                truncated_children = True
                break
            if child_depth > limits.max_depth:
                failed_child_sitemaps += 1
                continue
            if len(page_urls) >= limits.max_urls:
                break
            req_timeout = _remaining_timeout()
            if req_timeout is None:
                timed_out_children = True
                break
            if child in seen:
                continue
            seen.add(child)
            fetched_children += 1
            doc = _read_sitemap_document(
                child,
                timeout_seconds=req_timeout,
                max_bytes=max_bytes,
                log_tag="child_sitemap",
            )
            if doc is None:
                failed_child_sitemaps += 1
                continue
            root_tag, locs = doc
            if root_tag == "sitemapindex":
                if not locs:
                    empty_index_documents += 1
                elif child_depth < limits.max_depth:
                    child_sitemaps.extend((nested, child_depth + 1) for nested in locs)
                else:
                    failed_child_sitemaps += 1
                continue
            _record_leaf(root_tag, locs)

    # 4) Normalize + de-duplicate, drop fragments and query strings.
    parsed: list[str] = []
    have: set[str] = set()
    for u in page_urls:
        try:
            cleaned = _clean_page_url(u)
            if not cleaned or cleaned in have:
                continue
            # Only keep http(s) URLs.
            p = urlparse(cleaned)
        except ValueError:
            continue
        if p.scheme not in ("http", "https"):
            continue
        have.add(cleaned)
        parsed.append(cleaned)
        if len(parsed) >= limits.max_urls:
            break

    if not parsed:
        # Every sitemap that could be read was empty (and no child sitemap
        # failed): the inventory was emptied rather than never existing. Kept
        # distinct from no_sitemap so a site_links monitor can report "all URLs
        # removed" after a baseline.
        all_leaves_empty = bool(leaf_documents and empty_leaf_documents == leaf_documents)
        only_empty_indexes = bool(empty_index_documents and leaf_documents == 0)
        if (
            (all_leaves_empty or only_empty_indexes)
            and failed_child_sitemaps == 0
            and not timed_out_children
        ):
            raise SitemapError(
                "sitemap_empty",
                "The site's sitemap parsed but lists no page URLs.",
            )
        tried = ", ".join(_local_urls(base_url))
        raise SitemapError(
            "no_sitemap",
            f"No sitemap found for this site (tried {tried}, and robots.txt).",
        )
    if failed_child_sitemaps > 0 or truncated_children:
        raise SitemapError(
            "sitemap_partial",
            "Sitemap index discovery was incomplete "
            f"(failed_children={failed_child_sitemaps}, truncated={truncated_children}).",
        )
    return parsed


def sitemap_monitor_urls(
    base_url: str,
    *,
    timeout_seconds: int | None = None,
    max_response_bytes: int | None = None,
    max_urls: int = 5000,
    total_timeout_seconds: float | None = _MONITOR_TOTAL_TIMEOUT_SECONDS,
) -> list[str]:
    """Return the de-duplicated list of page URLs for a ``site_links`` monitor.

    Reuses :func:`discover_sitemap_urls` (the configured location, the standard
    ones, robots.txt, and sitemap-index recursion). Raises
    :class:`SitemapError` if no sitemap is found. ``code`` is ``sitemap_empty``
    when the sitemap exists but lists no pages.
    """
    try:
        return discover_sitemap_urls(
            base_url,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            max_urls=max_urls,
            total_timeout_seconds=total_timeout_seconds,
        )
    except SitemapError as exc:
        # An emptied sitemap is a readable answer ("everything was removed"),
        # not a missing one — mapping URLs from the provider would hide it.
        if exc.code == "sitemap_empty":
            raise
        if not context_dev.is_configured():
            raise
        from app.security.ssrf import SSRFError, validate_url_for_fetch

        try:
            validate_url_for_fetch(base_url, resolve_dns=True)
        except SSRFError as ssrf_exc:
            raise SitemapError(ssrf_exc.code, str(ssrf_exc)) from ssrf_exc
        settings = get_settings()
        timeout = timeout_seconds or settings.default_timeout_seconds
        try:
            mapped = context_dev.map_urls(
                base_url,
                max_links=max_urls,
                timeout_seconds=timeout,
            )
        except Exception as map_exc:  # noqa: BLE001 - provider is best-effort
            logger.warning("sitemap_map_fallback_failed url=%s error=%s", base_url, map_exc)
            raise exc from map_exc
        clean: list[str] = []
        for candidate in mapped:
            if candidate not in clean:
                clean.append(candidate)
            if len(clean) >= max_urls:
                break
        if not clean:
            raise
        logger.info("sitemap_map_fallback_used url=%s urls=%s", base_url, len(clean))
        return clean


def sitemap_monitor_text(
    base_url: str,
    *,
    timeout_seconds: int | None = None,
    max_response_bytes: int | None = None,
    max_urls: int = 5000,
) -> str:
    """Convenience wrapper: sitemap page URLs joined by newlines (stable order)."""
    urls = sitemap_monitor_urls(
        base_url,
        timeout_seconds=timeout_seconds,
        max_response_bytes=max_response_bytes,
        max_urls=max_urls,
    )
    return "\n".join(urls)


def name_from_url(url: str) -> str:
    """Derive a human-friendly monitor name from a page URL."""
    p = urlparse(url)
    path = p.path.rstrip("/")
    if not path or path == "/":
        return p.netloc or url
    # Use the last meaningful path segment as the name.
    segment = path.split("/")[-1]
    return f"{p.netloc} · {segment}" if segment else (p.netloc or url)
