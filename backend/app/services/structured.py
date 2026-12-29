"""JSON field and list-item extraction / structured diffs."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from app.services.extract import ExtractionError, normalize_text

_INT_TOKEN_RE = re.compile(r"-?\d+")
_CTRL_AND_WS_RE = re.compile(r"[\x00-\x20]+")
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:")


def _is_safe_list_href(value: str) -> bool:
    """Allow relative links and http(s) URLs; reject javascript:/data:/vbscript:/other schemes."""
    cleaned = _CTRL_AND_WS_RE.sub("", value).lower()
    if cleaned.startswith(("javascript:", "data:", "vbscript:")):
        return False
    if _SCHEME_RE.match(cleaned):
        return cleaned.startswith(("http://", "https://"))
    return True


def _reject_non_finite(constant: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-finite JSON constant not allowed: {constant}")


def _unwrap_playwright_json_pre(text: str) -> str | None:
    """Extract raw JSON from Chromium's minimal ``<body><pre>...</pre></body>`` wrapper."""
    stripped = (text or "").lstrip().lower()
    if not stripped.startswith(("<html", "<!doctype")):
        return None
    from selectolax.parser import HTMLParser

    tree = HTMLParser(text)
    body = tree.body
    if body is None:
        return None
    pre_node = None
    child = body.child
    while child is not None:
        if child.tag == "-text":
            if (child.text() or "").strip():
                return None
        elif child.tag == "pre" and pre_node is None:
            pre_node = child
        else:
            return None
        child = child.next
    if pre_node is None:
        return None
    if tree.head is not None and tree.head.css_first("script, iframe, object, embed") is not None:
        return None
    inner = pre_node.text()
    return inner if inner and inner.strip() else None


def parse_json_body(text: str) -> Any:
    """Parse JSON body, rejecting NaN/Infinity and unwrapping Playwright ``<pre>`` shells."""
    try:
        return json.loads(text, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        unwrapped = _unwrap_playwright_json_pre(text)
        if unwrapped is not None:
            try:
                return json.loads(unwrapped, parse_constant=_reject_non_finite)
            except (json.JSONDecodeError, ValueError, RecursionError):
                pass
        raise ExtractionError("extraction_failed", f"Response is not valid JSON: {exc}") from exc


def resolve_json_path(data: Any, path: str) -> Any:
    """Minimal JSONPath-like resolver: $.a.b[0].c, $.items[-1], or a.b.0.c"""
    if not path or path.strip() in ("$", ""):
        return data
    p = path.strip()
    if p.startswith("$."):
        p = p[2:]
    elif p.startswith("$"):
        p = p[1:].lstrip(".")
    if not p:
        return data

    # Split on . but keep [n] / [-n] / [*] indices with bracket-vs-dot origin
    tokens: list[tuple[str, bool]] = []
    token_re = re.compile(r"([^\[\]]+)|\[(-?\d+|\*)\]")
    for part in p.split("."):
        # e.g. items[0], items[-1], items[*], or items[0][1]
        pos = 0
        for m in token_re.finditer(part):
            if m.start() != pos:
                raise ExtractionError("selector_not_found", f"Invalid bracket selector in {path}")
            pos = m.end()
            name, idx = m.group(1), m.group(2)
            if name:
                tokens.append((name, False))
            if idx is not None:
                tokens.append((idx, idx == "*"))
        if pos != len(part):
            raise ExtractionError("selector_not_found", f"Invalid bracket selector in {path}")

    return _walk_json_tokens(data, tokens, path)


def _walk_json_tokens(cur: Any, tokens: list[tuple[str, bool]], path: str) -> Any:
    for idx, (tok, is_wildcard) in enumerate(tokens):
        if cur is None:
            raise ExtractionError("selector_not_found", f"Path not found near '{tok}' in {path}")
        if is_wildcard:
            if not isinstance(cur, list):
                raise ExtractionError(
                    "selector_not_found", f"Wildcard [*] requires array near '{tok}' in {path}"
                )
            rest = tokens[idx + 1 :]
            if not rest:
                return list(cur)
            has_nested_wildcard = any(w for _, w in rest)
            collected: list[Any] = []
            for item in cur:
                val = _walk_json_tokens(item, rest, path)
                if has_nested_wildcard and isinstance(val, list):
                    collected.extend(val)
                else:
                    collected.append(val)
            return collected
        if isinstance(cur, dict):
            if tok not in cur:
                raise ExtractionError("selector_not_found", f"Key '{tok}' missing in path {path}")
            cur = cur[tok]
        elif isinstance(cur, list):
            if not _INT_TOKEN_RE.fullmatch(tok):
                raise ExtractionError("selector_not_found", f"Invalid index '{tok}' in path {path}")
            i = int(tok)
            if i < -len(cur) or i >= len(cur):
                raise ExtractionError("selector_not_found", f"Index {i} missing in path {path}")
            cur = cur[i]
        else:
            raise ExtractionError("selector_not_found", f"Path not found near '{tok}' in {path}")
    return cur


def stable_json_dumps(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def extract_json_field(text: str, path: str) -> str:
    data = parse_json_body(text)
    value = resolve_json_path(data, path)
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return stable_json_dumps(value)
    return normalize_text(str(value))


@dataclass
class ListDiff:
    added: list[str]
    removed: list[str]
    modified: list[tuple[str, str]]  # only used when keyed
    summary: str
    normalized: str  # stable representation for hashing

    def as_text_diff(self) -> str:
        """Render the +/- diff.

        Items already carry their link targets (``extract_html_list`` emits
        ``[text](url)``), so a single renderer covers both plain and link-rich
        lists — there is deliberately no separate "link" renderer.
        """
        lines: list[str] = []
        for item in self.removed:
            lines.append(f"- {_display_item(item)}")
        for item in self.added:
            lines.append(f"+ {_display_item(item)}")
        for before, after in self.modified:
            lines.append(f"~ {_display_item(before)} → {_display_item(after)}")
        return "\n".join(lines) if lines else "(no list changes)"


def extract_html_list(
    html: str, css_selector: str, ignore_selectors: list[str] | None = None
) -> list[str]:
    from selectolax.parser import HTMLParser

    if not css_selector:
        raise ExtractionError("extraction_failed", "css_selector required for list_items HTML mode")
    tree = HTMLParser(html)
    for node in tree.css("script, style, noscript, template"):
        node.decompose()
    # Strip ignored selectors before matching the main selector (noise reduction)
    for sel in ignore_selectors or []:
        try:
            for n in tree.css(sel):
                n.decompose()
        except Exception as exc:  # noqa: BLE001
            raise ExtractionError("extraction_failed", f"Invalid ignore selector: {sel}") from exc
    try:
        nodes = tree.css(css_selector)
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError(
            "extraction_failed", f"Invalid list selector: {css_selector}"
        ) from exc
    if not nodes:
        raise ExtractionError(
            "selector_not_found", f"List selector matched nothing: {css_selector}"
        )
    items: list[str] = []
    for node in nodes[:2000]:
        t = re.sub(r"\s+", " ", normalize_text(node.text(separator=" ", strip=True))).strip()
        if not t:
            continue
        # Capture the link target so the diff renders as [text](url) (webdog-style).
        href = ""
        # 1) The matched node itself may be the link.
        if node.attributes:
            for attr in ("href", "src"):
                v = re.sub(r"[\r\n]+", "", (node.attributes.get(attr) or "").strip())
                if v:
                    href = v
                    break
        # 2) Most common case: the selector matches a container (li / article /
        #    .post) that *contains* an <a>. Grab the first nested link.
        if not href:
            link = node.css_first("a[href], a[src]")
            if link is not None and link.attributes:
                for attr in ("href", "src"):
                    v = re.sub(r"[\r\n]+", "", (link.attributes.get(attr) or "").strip())
                    if v:
                        href = v
                        break
        # 3) Fallback: climb to the nearest ancestor <a>.
        if not href:
            parent = node.parent
            for _ in range(4):
                if parent is None:
                    break
                if parent.tag == "a" and parent.attributes:
                    href = re.sub(r"[\r\n]+", "", (parent.attributes.get("href") or "").strip())
                    if href:
                        break
                parent = parent.parent
        if href and not _is_safe_list_href(href):
            href = ""
        items.append(f"[{t}]({href})" if href else t)
    return items


def list_to_normalized(items: list[str]) -> str:
    # Stable multiline representation for baseline hashing
    return "\n".join(f"- {item}" for item in items)


def items_from_normalized(text: str) -> list[str]:
    """Recover list items from a stored normalized representation.

    ``list_to_normalized`` prefixes every item with ``'- '``; this inverts it,
    dropping blank/partial lines. Used to rebuild the *previous* item set from
    snapshot text (the previous page itself is never re-fetched).
    """
    return [
        line[2:] if line.startswith("- ") else line
        for line in (text or "").splitlines()
        if line.strip()
    ]


PREVIEW_TRUNCATION_MARKER = "…[preview truncated – full content unavailable]"


def strip_preview_marker(text: str) -> str:
    """Drop the API's preview-truncation marker before parsing stored items.

    The marker is presentation metadata added by the change-detail endpoint
    when the full snapshot text is unavailable; it is never a watched fact.
    """
    return "\n".join(
        line for line in (text or "").splitlines() if line.strip() != PREVIEW_TRUNCATION_MARKER
    )


def _dedupe_keep_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


LINK_IDENTITY_MODES = frozenset({"list_items", "rss_feed"})


def diff_lists(before: list[str], after: list[str], *, mode: str | None = None) -> ListDiff:
    """Set-based list diff that preserves on-page order.

    Added items appear in their ``after`` order and removed items in their
    ``before`` order — alphabetical sorting used to scramble recency (e.g. new
    blog posts no longer surfaced first in alerts).

    ``mode`` selects identity resolution: only link-based modes (list_items,
    rss_feed) key items by href/mtw-id. Plain fact sets such as html_meta must
    be keyed by their whole text, or a meta value ending in ``[text](url)``
    collides with another fact. Omitting ``mode`` keeps legacy behavior for
    direct callers and tests.
    """
    use_link_identity = mode is None or mode in LINK_IDENTITY_MODES

    def identity(item: str) -> str:
        if use_link_identity:
            match = re.search(r"<!--mtw-id:(.*?)-->$", item)
            if match:
                return f"id:{match.group(1)}"
            # Link items are emitted as "[text](url)". The href is the stable
            # identity: editing link text is a modification, not remove + add.
            link = re.search(r"\[[^\]]*\]\(([^)]+)\)\s*$", item)
            if link and link.group(1):
                return f"href:{link.group(1)}"
        return f"item:{item}"

    before_by_id = {identity(item): item for item in before}
    after_by_id = {identity(item): item for item in after}
    added = _dedupe_keep_order(item for item in after if identity(item) not in before_by_id)
    removed = _dedupe_keep_order(item for item in before if identity(item) not in after_by_id)
    modified = [
        (before_by_id[identity(item)], item)
        for item in after
        if identity(item) in before_by_id and before_by_id[identity(item)] != item
    ]
    summary_parts = []
    if added:
        summary_parts.append(f"+{len(added)} added")
    if removed:
        summary_parts.append(f"-{len(removed)} removed")
    if modified:
        summary_parts.append(f"~{len(modified)} updated")
    if not summary_parts:
        summary = "List unchanged"
    else:
        summary = "List changed: " + ", ".join(summary_parts)
    return ListDiff(
        added=added,
        removed=removed,
        modified=modified,
        summary=summary,
        normalized=list_to_normalized(after),
    )


_MTW_ID_RE = re.compile(r"<!--mtw-id:[^\n]*?-->$", re.MULTILINE)


def strip_item_identities(text: str) -> str:
    """Strip internal ``<!--mtw-id:...-->`` identity suffixes from stored snapshot text."""
    if not text or "<!--mtw-id:" not in text:
        return text
    return _MTW_ID_RE.sub("", text)


def _display_item(item: str) -> str:
    """Hide feed identity metadata from the user-facing diff."""
    return strip_item_identities(item)
