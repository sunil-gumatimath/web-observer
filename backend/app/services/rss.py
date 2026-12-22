"""RSS/Atom feed item extraction."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from urllib.parse import quote, urlparse

from app.services.extract import ExtractionError

ATOM_NS = "http://www.w3.org/2005/Atom"
# Namespaces are compared lowercased (see ``_split_tag``), so the Atom namespace
# needs its comparable form: matching the verbatim URL meant ``<atom:link>``
# inside an RSS ``<item>`` was never recognised as part of the feed.
_ATOM_NS_LOWER = ATOM_NS.lower()
_RSS_1_0_NS_LOWER = "http://purl.org/rss/1.0/"

# Link relations that identify the item itself. Anything else ("self",
# "enclosure", "replies", ...) points at the feed or an asset, so it may only be
# used when the item carries no alternate link at all.
_ENTRY_LINK_RELS = frozenset(("", "alternate"))


def _is_http_url(value: str) -> bool:
    """Return True when *value* is a usable http(s) URL (not an opaque GUID)."""
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _split_tag(tag: object) -> tuple[str, str]:
    """``(namespace, local_name)`` for an ElementTree tag, both lowercased."""
    if not isinstance(tag, str):
        return "", ""
    namespace, _, local_name = tag.rpartition("}")
    return namespace.lstrip("{").lower(), local_name.lower()


def _local_name(tag: object) -> str:
    return _split_tag(tag)[1]


def _belongs_to_feed(node: ET.Element, parent_ns: str, root_ns: str) -> bool:
    """True when *node* uses the feed's own vocabulary, not an extension one.

    Namespaced look-alikes strip to the same local name (``itunes:title``,
    ``media:title``, ``dc:title`` all end up as ``title``), so matching on the
    name alone let a vendor element stand in for the item's real ``<title>``.
    Unqualified, inherited and Atom elements are accepted; foreign extension
    namespaces are skipped.
    """
    namespace, _ = _split_tag(node.tag)
    return not namespace or namespace in (parent_ns, root_ns, _ATOM_NS_LOWER)


def _extract_entry_fields(
    entry: ET.Element, root_ns: str, *, prefer_text_link: bool = False
) -> tuple[str, str, str]:
    """Return ``(title, link, entry_id)`` for one Atom ``<entry>`` or RSS ``<item>``.

    The first value of each field wins, so document order stays meaningful:
    the entry's own (alternate/unspecified) link beats a ``rel="self"`` one
    no matter where the producer put it.
    """
    entry_ns = _split_tag(entry.tag)[0]
    title = ""
    link = ""
    fallback_link = ""
    entry_id = ""
    for child in entry:
        if not _belongs_to_feed(child, entry_ns, root_ns):
            continue
        name = _local_name(child.tag)
        if name == "title":
            value = (child.text or "").strip()
            if value and not title:
                title = value
        elif name == "link":
            href_attr = (child.attrib.get("href") or "").strip()
            text_val = (child.text or "").strip()
            href = (text_val or href_attr) if prefer_text_link else (href_attr or text_val)
            if not href or not _is_http_url(href):
                continue
            rel = (child.attrib.get("rel") or "").strip().lower()
            if rel in _ENTRY_LINK_RELS:
                if not link:
                    link = href
            elif not fallback_link:
                fallback_link = href
        elif name in ("id", "guid"):
            value = (child.text or "").strip()
            if value and not entry_id:
                entry_id = value
    return title, (link or fallback_link), entry_id


def extract_rss_items(text: str, *, include_identity: bool = False) -> list[str]:
    """Parse RSS/Atom XML into display items, optionally including diff identities."""
    text = (text or "").strip()
    if not text:
        raise ExtractionError("extraction_failed", "Empty RSS feed")
    # Strip BOM (fetcher already decoded bytes to str; pass str directly so an
    # XML prolog like encoding="ISO-8859-1" is not re-applied to UTF-8 bytes).
    if text.startswith("\ufeff"):
        text = text[1:]
    text_lower = text.lower()
    if "<!doctype" in text_lower or "<!entity" in text_lower:
        raise ExtractionError(
            "extraction_failed", "RSS/Atom XML must not contain DTD or ENTITY declarations"
        )
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ExtractionError("extraction_failed", f"Invalid RSS/Atom XML: {exc}") from exc

    root_ns, root_name = _split_tag(root.tag)
    items: list[str] = []

    def _append(label: str, href: str, identity: str) -> None:
        clean_label = (
            " ".join(label.splitlines())[:1000]
            .replace("-->", "--&gt;")
            .replace("[", "\\[")
            .replace("]", "\\]")
        )
        clean_href = (
            "".join(href.splitlines())[:2048]
            .replace("-->", "")
            .replace("(", "%28")
            .replace(")", "%29")
            if href and _is_http_url(href)
            else ""
        )
        item = f"[{clean_label}]({clean_href})" if clean_href else clean_label
        items.append(
            f"{item}<!--mtw-id:{quote(identity, safe='')}-->"
            if identity and include_identity
            else item
        )

    # Detect Atom vs RSS by the root element itself.
    if root_name == "feed":
        # Atom: <entry><title> + <link href> + <id>
        entries = root.findall("atom:entry", {"atom": ATOM_NS})
        if not entries:
            entries = [
                e
                for e in root.iter()
                if _local_name(e.tag) == "entry" and _belongs_to_feed(e, root_ns, root_ns)
            ]
        for entry in entries:
            title, link, entry_id = _extract_entry_fields(entry, root_ns, prefer_text_link=False)
            label = title or entry_id or link
            if not label:
                continue
            href = link or (entry_id if _is_http_url(entry_id) else "")
            _append(label, href, entry_id or link)
    else:
        # RSS: <channel><item><title>/<link>/<guid> (also RSS 1.0 / RDF items)
        rss_ns = _RSS_1_0_NS_LOWER if root_name == "rdf" else root_ns
        for node in root.iter():
            if _local_name(node.tag) != "item" or not _belongs_to_feed(node, rss_ns, root_ns):
                continue
            title, link, guid = _extract_entry_fields(node, root_ns, prefer_text_link=True)
            label = title or guid or link
            if not label:
                continue
            href = link or (guid if _is_http_url(guid) else "")
            _append(label, href, guid or link)

    if not items:
        # A feed that parses but carries zero entries is a readable result, not
        # a broken extraction: the pipeline reports the empty list as a change
        # once a baseline exists. Invalid XML above keeps "extraction_failed".
        raise ExtractionError("no_items", "RSS feed contained no items")
    return items
