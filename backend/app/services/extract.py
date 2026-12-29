"""Content extraction and deterministic normalization."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import unicodedata
from collections import deque
from functools import lru_cache
from typing import Any

import regex
from selectolax.parser import HTMLParser

logger = logging.getLogger(__name__)

try:
    from markdownify import markdownify
except ImportError:  # pragma: no cover - fallback when the optional dep is missing
    markdownify = None

try:
    import trafilatura
except ImportError:  # pragma: no cover - fallback when the optional dep is missing
    trafilatura = None


class ExtractionError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


_WS_RE = re.compile(r"[ \t]+")
_BLANK_RE = re.compile(r"\n{3,}")
# Trailing whitespace-only lines (blank lines that still carry spaces/tabs).
_WS_ONLY_LINE_RE = re.compile(r"^[ \t]+$", re.MULTILINE)
_EMPTY_LINK_RE = re.compile(r"\[\s*\]\(([^)\s]+)\)")
_INLINE_IMG_PAD_RE = re.compile(r"(!\[[^\]]*\]\([^)\s]+\))(?=[A-Za-z0-9])")
_ANY_WS_RE = re.compile(r"\s+")
_DIGIT_RE = re.compile(r"\d")
_SEP_RE = re.compile(r"[.,]")


@lru_cache(maxsize=256)
def _compile_ignore_regex(pattern: str) -> Any:
    # pi-lens-ignore: python-unsafe-regex - validated, time-bounded, auth-scoped
    return regex.compile(pattern, flags=regex.MULTILINE)


_NON_CONTENT_TAGS = "script, style, noscript, template, video, audio, canvas, svg, iframe"


def _decompose_non_content(tree: HTMLParser) -> None:
    """Remove executable, styling, and non-text media/fallback elements."""
    for node in tree.css(_NON_CONTENT_TAGS):
        node.decompose()


def _decompose_ignore_selectors(
    tree: HTMLParser, ignore_selectors: list[str] | None, *, strict: bool = True
) -> None:
    """Remove elements matching user-configured ignore selectors from *tree*."""
    for selector in ignore_selectors or []:
        if not selector or not str(selector).strip():
            continue
        try:
            for node in tree.css(str(selector).strip()):
                node.decompose()
        except Exception as exc:  # noqa: BLE001
            if not strict:
                logger.warning(
                    "invalid_ignore_selector_skipped selector=%s error=%s", selector, exc
                )
                continue
            raise ExtractionError(
                "extraction_failed", f"Invalid ignore selector: {selector}"
            ) from exc


def extract_text(
    html: str,
    *,
    ignore_selectors: list[str] | None = None,
    ignore_regexes: list[str] | None = None,
) -> str:
    tree = HTMLParser(html)
    _decompose_non_content(tree)

    # User-configured ignore selectors (noise reduction)
    _decompose_ignore_selectors(tree, ignore_selectors)

    body = tree.body
    raw = body.text(separator="\n", strip=True) if body else tree.text(separator="\n", strip=True)

    text = normalize_text(raw)
    return apply_ignore_regexes(text, ignore_regexes or [])


_PLAIN_TEXT_MIME_TYPES = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/x-markdown",
        "text/csv",
        "text/tab-separated-values",
        "text/yaml",
        "application/yaml",
        "application/x-yaml",
    }
)


def is_plain_text_content_type(content_type: str | None) -> bool:
    """Return True when *content_type* is a line-oriented text format (not HTML)."""
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return mime in _PLAIN_TEXT_MIME_TYPES


def extract_plain_text(
    text: str,
    *,
    ignore_regexes: list[str] | None = None,
) -> str:
    """Normalize raw plain-text / Markdown / YAML / CSV without HTML parsing."""
    cleaned = apply_ignore_regexes(
        normalize_markdown_text(text),
        ignore_regexes or [],
        preserve_markdown=True,
    )
    if not cleaned.strip():
        raise ExtractionError("extraction_failed", "No readable plain-text content extracted")
    return cleaned


# Runtime defense-in-depth for stored regexes (schemas already validate new
# input, but rows created before that cap may hold more/longer patterns):
# oversized workload is skipped rather than stalling a shared check worker.
_MAX_IGNORE_REGEX_PATTERNS = 20
_MAX_IGNORE_REGEX_PATTERN_LEN = 256
_MAX_IGNORE_REGEX_TEXT_CHARS = 1_000_000
_IGNORE_REGEX_TIMEOUT_SECONDS = 0.25


def apply_ignore_regexes(text: str, patterns: list[str], *, preserve_markdown: bool = False) -> str:
    if len(patterns) > _MAX_IGNORE_REGEX_PATTERNS:
        raise ExtractionError(
            "normalization_failed",
            f"Too many ignore regexes (max {_MAX_IGNORE_REGEX_PATTERNS})",
        )
    if len(text) > _MAX_IGNORE_REGEX_TEXT_CHARS:
        # A pathological pattern over a multi-megabyte body can pin a worker
        # CPU core for minutes. Above the cap the regex pass is skipped
        # (deterministically), trading noise-filtering for bounded latency.
        logger.warning(
            "ignore_regexes_skipped len=%d cap=%d patterns=%d",
            len(text),
            _MAX_IGNORE_REGEX_TEXT_CHARS,
            len(patterns),
        )
        return normalize_markdown_text(text) if preserve_markdown else normalize_text(text)
    for pattern in patterns:
        if not pattern:
            continue
        if len(pattern) > _MAX_IGNORE_REGEX_PATTERN_LEN:
            raise ExtractionError(
                "normalization_failed",
                f"Ignore regex longer than {_MAX_IGNORE_REGEX_PATTERN_LEN} characters",
            )
        try:
            rx = _compile_ignore_regex(pattern)
        except (regex.error, re.error) as exc:
            raise ExtractionError(
                "normalization_failed", f"Invalid ignore regex: {pattern}"
            ) from exc
        try:
            text = rx.sub("", text, timeout=_IGNORE_REGEX_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            logger.warning("ignore_regex_timeout pattern=%r len=%d", pattern, len(text))
            raise ExtractionError(
                "normalization_failed", f"Ignore regex timed out: {pattern}"
            ) from exc
    return normalize_markdown_text(text) if preserve_markdown else normalize_text(text)


def _should_pad_after(el: Any) -> bool:
    nxt = getattr(el, "next_sibling", None)
    if nxt is None:
        return False
    if isinstance(nxt, str):
        return bool(nxt) and nxt[0] not in " \t\n\r.,;:!?)]}\"'"
    return True


def _should_pad_before(el: Any) -> bool:
    prev = getattr(el, "previous_sibling", None)
    if prev is None:
        return False
    if isinstance(prev, str):
        return bool(prev) and prev[-1] not in " \t\n\r([{\"'"
    return True


if markdownify is not None:
    from markdownify import MarkdownConverter

    class _ObserverMarkdownConverter(MarkdownConverter):
        """Preserve spacing across unstyled React/Tailwind span/div/time wrappers."""

        _INLINE_CONTAINERS = frozenset(
            {"a", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "p", "blockquote"}
        )

        def convert_div(
            self, el: Any, text: str, parent_tags: set[str] | None = None, **kwargs: Any
        ) -> str:
            if parent_tags and ("pre" in parent_tags or "code" in parent_tags):
                return text or ""
            stripped = (text or "").strip()
            if not stripped:
                return ""
            if parent_tags and (parent_tags & self._INLINE_CONTAINERS):
                prefix = " " if _should_pad_before(el) else ""
                suffix = " " if _should_pad_after(el) else ""
                return f"{prefix}{stripped}{suffix}"
            return f"\n\n{stripped}\n\n"

        convert_section = convert_div
        convert_article = convert_div
        convert_figure = convert_div
        convert_figcaption = convert_div
        convert_dl = convert_div
        convert_dt = convert_div
        convert_dd = convert_div

        def convert_span(
            self, el: Any, text: str, parent_tags: set[str] | None = None, **kwargs: Any
        ) -> str:
            if not text or (parent_tags and ("pre" in parent_tags or "code" in parent_tags)):
                return text or ""
            if not text.strip():
                return text
            prefix = " " if _should_pad_before(el) else ""
            suffix = " " if _should_pad_after(el) else ""
            return f"{prefix}{text.strip()}{suffix}"

        convert_time = convert_span
        convert_small = convert_span
        convert_label = convert_span

        def convert_a(
            self, el: Any, text: str, parent_tags: set[str] | None = None, **kwargs: Any
        ) -> str:
            res = super().convert_a(el, text, parent_tags=parent_tags, **kwargs)  # type: ignore[attr-defined]
            if not res:
                return ""
            prefix = " " if _should_pad_before(el) else ""
            suffix = " " if _should_pad_after(el) else ""
            return f"{prefix}{res}{suffix}"


def _normalize_markdown_fragment(text: str) -> str:
    """Normalize Markdown from HTML conversion while preserving paragraph breaks."""
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _EMPTY_LINK_RE.sub(r"\1", text)
    # Ensure inline images followed immediately by link/card text have a space
    text = _INLINE_IMG_PAD_RE.sub(r"\1 ", text)
    lines = [_WS_RE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = _BLANK_RE.sub("\n\n", text)
    return text.strip()


_MARKDOWN_CONVERTER_KWARGS: dict[str, Any] = {
    "heading_style": "ATX",
    "bullets": "-",
    "convert": [
        "a",
        "img",
        "strong",
        "em",
        "code",
        "pre",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "blockquote",
        "table",
        "div",
        "section",
        "article",
        "figure",
        "figcaption",
        "dl",
        "dt",
        "dd",
        "span",
        "time",
        "small",
        "label",
    ],
    # Without this, markdownify silently drops any <img> whose direct
    # parent is an inline element (<a><img></a>, <span>, <p> wrappers...)
    # and keeps only its alt text — losing most linked logos/thumbnails.
    "keep_inline_images_in": [
        "a",
        "p",
        "div",
        "td",
        "th",
        "li",
        "span",
        "figure",
    ],
}


def _fragment_to_markdown(
    fragment_html: str,
    *,
    ignore_regexes: list[str] | None = None,
) -> str:
    """Convert already-cleaned HTML markup to normalized Markdown."""
    if markdownify is None:
        return extract_text(fragment_html, ignore_regexes=ignore_regexes)
    converter = _ObserverMarkdownConverter(**_MARKDOWN_CONVERTER_KWARGS)
    try:
        md_text = converter.convert(fragment_html)
    except RecursionError as exc:
        raise ExtractionError(
            "extraction_failed",
            "HTML nesting is too deep to convert to Markdown",
        ) from exc
    text = _normalize_markdown_fragment(md_text)
    return apply_ignore_regexes(text, ignore_regexes or [], preserve_markdown=True)


def extract_markdown(
    html: str,
    *,
    ignore_selectors: list[str] | None = None,
    ignore_regexes: list[str] | None = None,
) -> str:
    """Convert a page to readable Markdown for ``page_content`` monitors.

    Unlike :func:`extract_text` (which flattens the DOM to bare text), this
    preserves headings, links, lists, emphasis and images so the line-level
    diff (``unified_diff``) reads like a document diff rather than a wall of
    plain text. Same noise-reduction hooks as :func:`extract_text`.
    """
    tree = HTMLParser(html)
    _decompose_non_content(tree)
    _strip_boilerplate(tree)
    _decompose_ignore_selectors(tree, ignore_selectors)

    body = tree.body
    body_html = (body.html if body else tree.html) or ""
    return _fragment_to_markdown(body_html, ignore_regexes=ignore_regexes)


def extract_selector_markdown(
    html: str,
    css_selector: str,
    *,
    ignore_selectors: list[str] | None = None,
    ignore_regexes: list[str] | None = None,
) -> str:
    """Extract only elements matching *css_selector* as readable Markdown.

    Boilerplate stripping is intentionally skipped when a user explicitly
    scopes ``page_content`` to a CSS selector so targets inside ``<header>``,
    ``<aside>``, ``<nav>``, or ``<footer>`` remain reachable.
    """
    selector = (css_selector or "").strip()
    if not selector:
        raise ExtractionError("extraction_failed", "css_selector must not be blank")

    tree = HTMLParser(html)
    _decompose_non_content(tree)
    _decompose_ignore_selectors(tree, ignore_selectors)

    try:
        nodes = tree.css(selector)
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError("extraction_failed", f"Invalid CSS selector: {selector}") from exc
    if not nodes:
        raise ExtractionError("selector_not_found", f"CSS selector matched nothing: {selector}")

    fragment_html = "\n".join(node.html or "" for node in nodes)
    return _fragment_to_markdown(fragment_html, ignore_regexes=ignore_regexes)


def normalize_text(text: str) -> str:
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Clean empty link tokens like [](url) -> url
    text = _EMPTY_LINK_RE.sub(r"\1", text)
    lines = [_WS_RE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line != "")
    text = _BLANK_RE.sub("\n\n", text)
    return text.strip()


def normalize_markdown_text(text: str) -> str:
    """Normalize a markdown document while preserving its block structure.

    :func:`normalize_text` is meant for scraped page text: it trims every
    line and drops blank lines. That is destructive for markdown, so a
    README monitor used it and the result rendered badly — paragraph breaks
    disappeared, nested lists flattened, and indented code blocks lost their
    indentation (which also produced noisy diffs).

    This variant keeps the document shape intact:
    - line endings are normalized to ``\\n`` and a BOM is dropped;
    - blank lines, indentation and trailing spaces are preserved (they are
      meaningful in markdown: paragraph breaks, nested lists, hard line
      breaks, indented code);
    - runs of 3+ blank lines collapse to a single blank line;
    - leading/trailing blank lines are trimmed.

    HTML entities are deliberately *not* unescaped here: ``&lt;div&gt;``
    inside a fenced code block must stay literal, and the markdown
    renderer decodes entities for display anyway.
    """
    if not text:
        return ""
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Normalize whitespace-only lines to truly empty lines so blank-line
    # runs collapse consistently (indentation of blank lines is meaningless).
    text = _WS_ONLY_LINE_RE.sub("", text)
    # Collapse 3+ newlines (2+ blank lines) into a single blank line.
    text = _BLANK_RE.sub("\n\n", text)
    return text.strip("\n")


# Minimum readable size for a main-content extraction to be trusted. Below this
# the detector most likely missed the real content (or the page is a shell), so
# we fall back to whole-body markdown.
_MIN_MAIN_CONTENT_CHARS = 200


_COOKIE_ATTR_TOKENS = (
    "cookie",
    "consent",
    "onetrust",
    "cookiebot",
    "cybotcookiebot",
    "didomi",
    "trustarc",
    "osano",
    "termly",
)

_COOKIE_CONSENT_PHRASES = (
    "we use cookies",
    "this site uses cookies",
    "this website uses cookies",
    "uses cookies to",
    "cookie preferences",
    "cookie settings",
    "manage cookies",
    "manage preferences",
    "accept all cookies",
    "reject non-essential",
)


def _is_cookie_consent_text(text: str) -> bool:
    """Return True when *text* looks like a compact cookie-consent notice."""
    compact = _WS_RE.sub(" ", (text or "").replace("\n", " ")).strip().lower()
    if not compact or len(compact) > 900 or "cookie" not in compact:
        return False
    return any(phrase in compact for phrase in _COOKIE_CONSENT_PHRASES)


def _has_cookie_attr(node: Any) -> bool:
    for attr in ("id", "class", "aria-label", "data-testid"):
        val = (node.attributes.get(attr) or "").lower()
        if any(tok in val for tok in _COOKIE_ATTR_TOKENS):
            return True
    return False


def _is_dialog_node(node: Any) -> bool:
    if node.tag == "dialog":
        return True
    role = (node.attributes.get("role") or "").strip().lower()
    aria_modal = (node.attributes.get("aria-modal") or "").strip().lower()
    return role in {"dialog", "alertdialog"} or aria_modal == "true"


def _inside_tags(node: Any, tags: tuple[str, ...]) -> bool:
    cur = node.parent
    while cur is not None:
        if cur.tag in tags:
            return True
        cur = cur.parent
    return False


_COOKIE_BANNER_SELECTOR = (
    "#onetrust-banner-sdk, #onetrust-consent-sdk, #CybotCookiebotDialog, "
    "#cookie-banner, #cookie-consent, #cookie-notice, #gdpr-cookie-notice, "
    '[data-testid="cookie-banner"], [data-cookieconsent]'
)
_BOILERPLATE_SELECTOR = (
    "nav, header, footer, aside, button, select, input, textarea, "
    '[role="navigation"], [role="banner"], [role="contentinfo"], '
    '[role="toolbar"], [role="combobox"], [role="listbox"], [role="tablist"], '
    ".nav, .navbar, .header, .footer, .cookie, .cookies"
)


_MAX_COOKIE_SCAN_DEPTH = 64


def _dom_depth(node: Any, limit: int = _MAX_COOKIE_SCAN_DEPTH) -> int:
    depth = 0
    cur = node.parent
    while cur is not None:
        depth += 1
        if depth > limit:
            return depth
        cur = cur.parent
    return depth


def _strip_cookie_banners(tree: HTMLParser) -> None:
    """Remove cookie/consent modals and floating banners without touching articles."""
    # Precompute ancestors of <main>/<article> in O(depth * count) so we never
    # run O(subtree) node.css_first("main, article") inside the node loop.
    main_ancestors: set[Any] = set()
    for m in tree.css("main, article"):
        cur: Any = m
        while cur is not None:
            nid = cur.mem_id
            if nid in main_ancestors:
                break
            main_ancestors.add(nid)
            cur = cur.parent

    try:
        for node in tree.css(_COOKIE_BANNER_SELECTOR):
            if node.parent is not None and node.mem_id not in main_ancestors:
                node.decompose()
    except Exception:
        pass

    candidates = tree.css(
        "dialog, [role], [aria-modal], [id], [class], [aria-label], div, section, aside, p"
    )
    # Process deepest candidates first (reversed document order) so an inner
    # cookie notice is decomposed before any wrapper around it, avoiding
    # O(N^2) subtree text() + iter() rescans on deeply nested markup.
    for node in reversed(candidates):
        if node.parent is None:
            continue
        if node.tag in {"html", "body", "main", "article"}:
            continue
        if node.mem_id in main_ancestors:
            continue

        is_dialog_or_attr = _is_dialog_node(node) or _has_cookie_attr(node)
        if not is_dialog_or_attr and _dom_depth(node) > _MAX_COOKIE_SCAN_DEPTH:
            continue
        if not is_dialog_or_attr and _inside_tags(node, ("main", "article")):
            continue

        raw_text = node.text(separator=" ", strip=True)
        limit = 1200 if is_dialog_or_attr else 700
        if len(raw_text) > limit or not _is_cookie_consent_text(raw_text):
            continue

        node.decompose()


def _strip_boilerplate(tree: HTMLParser) -> None:
    """Remove common chrome that trafilatura/markdownify miss on React-heavy pages."""
    try:
        for node in tree.css(_BOILERPLATE_SELECTOR):
            if node.parent is not None:
                node.decompose()
    except Exception:
        pass
    _strip_cookie_banners(tree)


def extract_main_markdown(
    html: str,
    *,
    base_url: str | None = None,
    ignore_selectors: list[str] | None = None,
    ignore_regexes: list[str] | None = None,
) -> str | None:
    """Extract the *main content* of a page as markdown (webdog parity).

    Uses trafilatura's readability engine — the self-hosted equivalent of
    Context.dev's ``useMainContentOnly`` scrape — so navigation bars, headers,
    footers, cookie banners and ads are stripped before conversion. Returns
    ``None`` when no main content could be detected or the result is too small;
    callers should fall back to :func:`extract_markdown` (whole body).
    """
    if trafilatura is None:
        return None

    # Pre-clean with the same noise hooks as extract_text/extract_markdown so
    # user-configured ignore selectors still apply before detection.
    tree = HTMLParser(html)
    _decompose_non_content(tree)
    _strip_boilerplate(tree)
    _decompose_ignore_selectors(tree, ignore_selectors)
    cleaned = tree.html or html

    try:
        md = trafilatura.extract(
            cleaned,
            url=base_url or None,
            output_format="markdown",
            include_images=True,
            include_links=True,
            include_tables=True,
            include_formatting=True,
            favor_recall=True,
        )
    except Exception:  # noqa: BLE001 - extraction must never crash a check
        logger.exception("trafilatura main-content extraction failed; falling back")
        return None

    if not md or len(md.strip()) < _MIN_MAIN_CONTENT_CHARS:
        return None
    if _is_cookie_consent_text(md):
        return None

    # News/index pages made of card grids can make trafilatura discard most of
    # <main> and return only a small stray paragraph. Fall back to whole-body
    # markdown when <main> holds substantially more structured content.
    main_node = tree.css_first('main, [role="main"]')
    if main_node is not None:
        main_text = _WS_RE.sub(" ", main_node.text(separator=" ", strip=True)).strip()
        if len(main_text) >= 600 and len(md.strip()) < len(main_text) * 0.2:
            return None

    # trafilatura emits markdown where blank lines and indentation matter.
    # normalize_text() strips both, so an unchanged page could hash differently
    # on the next run (flapping); keep the block structure instead.
    text = normalize_markdown_text(md)
    return apply_ignore_regexes(text, ignore_regexes or [], preserve_markdown=True)


def content_hash(normalized_text: str) -> str:
    return hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Price extraction (product_price mode)
# ---------------------------------------------------------------------------

# Currency symbols we recognise when auto-detecting a price.
_PRICE_SYMBOLS = "$€£¥₹"
_SYMBOL_TO_CODE = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
}
_PREFIXED_PRICE_SYMBOLS = {
    "CAD$": "CAD",
    "CA$": "CAD",
    "AU$": "AUD",
    "A$": "AUD",
    "NZ$": "NZD",
    "HK$": "HKD",
    "SG$": "SGD",
    "S$": "SGD",
    "NT$": "TWD",
    "MX$": "MXN",
    "R$": "BRL",
    "US$": "USD",
    "RMB¥": "CNY",
    "CN¥": "CNY",
}
# ISO codes recognised before/after an amount.
_PRICE_CODES = (
    "USD",
    "EUR",
    "GBP",
    "JPY",
    "INR",
    "CAD",
    "AUD",
    "CHF",
    "CNY",
    "BRL",
    "SEK",
    "NOK",
    "DKK",
    "PLN",
    "CZK",
    "HUF",
    "MXN",
    "ZAR",
    "SGD",
    "HKD",
    "NZD",
    "TWD",
    "TRY",
    "AED",
    "SAR",
    "ILS",
    "KRW",
    "THB",
)

# Do NOT include whitespace in the amount itself: a page with a compare-at
# price ("$19.99 24.99") must yield two candidates, not one fictitious number.
_AMOUNT = r"(\d[\d.,]*)"


def _normalize_amount(raw: str, *, dot_is_grouping: bool = False) -> str:
    """Canonicalize a matched amount to dot-decimal without grouping.

    Handles both ``1,234.56`` and ``1.234,56`` conventions: when both
    separators appear, the *last* one is the decimal separator. A lone comma
    followed by 1–2 digits is decimal (``19,99``); a lone separator followed
    A dot with a 3-digit tail stays decimal (``10.000``, ``0.500``); a comma
    with a 3-digit tail is a thousands group (``1,200``). Trailing-symbol
    (European) prices opt into dot-as-grouping at the candidate layer.
    """
    s = _ANY_WS_RE.sub("", raw).strip(".,")
    if not s or not _DIGIT_RE.search(s):
        return ""
    last_dot, last_comma = s.rfind("."), s.rfind(",")
    if last_dot != -1 and last_comma != -1:
        # Both present → later one separates decimals, the other groups.
        dec_idx = max(last_dot, last_comma)
        dec_part = s[dec_idx + 1 :]
        int_part = _SEP_RE.sub("", s[:dec_idx])
        return f"{int_part}.{dec_part}"
    sep_char = "." if last_dot != -1 else ("," if last_comma != -1 else "")
    if sep_char:
        head, _, tail = s.rpartition(sep_char)
        if head and len(tail) == 3 and (sep_char == "," or (sep_char == "." and dot_is_grouping)):
            # A 3-digit group: ``1,200`` everywhere, and ``1.200 ¥`` on the
            # trailing-symbol (European) path. Bare ``10.000``/``0.500``
            # keep their dot: losing it would 1000x the price.
            return _SEP_RE.sub("", s)
        if sep_char == "." and s.count(".") > 1:
            # Multiple dots are grouping (``1.234.567``).
            return _SEP_RE.sub("", s)
        if (sep_char == "." and len(tail) >= 1) or 1 <= len(tail) <= 3:
            # ``19.99``, ``19.9999``, ``19,99``, ``10.000``, ``0.500``.
            return f"{head.replace(',', '').replace('.', '')}.{tail}"
        return _SEP_RE.sub("", s)
    return s


# Labels marking the current price vs a struck-through compare-at price.
# Only text *preceding* a candidate is inspected: in "Was $99, now $49" the
# first candidate must not be tagged "now" by the second one's label.
_CURRENT_PRICE_RE = re.compile(r"\b(now|final|current|sale|today)\b", re.I)
_COMPARE_AT_RE = re.compile(r"\b(was|old|reg(?:ular)?|compare(?:-at)?|rrp|list)\b", re.I)


_PRICE_SYM_CLS = re.escape(_PRICE_SYMBOLS)
_PRICE_CODE_ALT = "|".join(_PRICE_CODES)
_PRICE_PREFIX_ALT = "|".join(
    re.escape(p) for p in sorted(_PREFIXED_PRICE_SYMBOLS, key=len, reverse=True)
)
_PREFIXED_PRICE_RE = re.compile(rf"(?<![A-Za-z])({_PRICE_PREFIX_ALT})\s*{_AMOUNT}", re.IGNORECASE)
_SYMBOL_LED_PRICE_RE = re.compile(rf"([{_PRICE_SYM_CLS}])\s*{_AMOUNT}")
_SYMBOL_AFTER_PRICE_RE = re.compile(rf"{_AMOUNT}\s*([{_PRICE_SYM_CLS}])")
_CODE_BEFORE_PRICE_RE = re.compile(rf"\b({_PRICE_CODE_ALT})\s*{_AMOUNT}")
_CODE_AFTER_PRICE_RE = re.compile(rf"{_AMOUNT}\s*\b({_PRICE_CODE_ALT})\b", re.IGNORECASE)
_BARE_PRICE_RE = re.compile(r"(?:price|cost|amount)\D{0,20}?" + _AMOUNT, re.I)


def _price_candidates(text: str) -> list[tuple[int, str, str]]:
    """Candidates as ``(position, value, preceding_context)`` in page order."""
    candidates: list[tuple[int, str, str]] = []

    def add(position: int, code: str, amount_raw: str, *, dot_grouping: bool = False) -> None:
        amount = _normalize_amount(amount_raw, dot_is_grouping=dot_grouping)
        if amount:
            context = text[max(0, position - 64) : position].lower()
            candidates.append((position, f"{code} {amount}", context))

    # 0) Prefixed symbols (CA$19.99, A$29.99, R$99,90, CN¥100, etc.) take
    #    precedence over bare '$' / '¥' at the same position.
    covered_symbol_positions: set[int] = set()
    for match in _PREFIXED_PRICE_RE.finditer(text):
        prefix = match.group(1).upper()
        code = _PREFIXED_PRICE_SYMBOLS.get(prefix)
        if code:
            add(match.start(), code, match.group(2))
            covered_symbol_positions.add(match.start(1) + len(prefix) - 1)

    # 1) Symbol-led: $19.99, € 20, £15.00, ¥1,200
    for match in _SYMBOL_LED_PRICE_RE.finditer(text):
        if match.start(1) in covered_symbol_positions:
            continue
        add(match.start(), _SYMBOL_TO_CODE.get(match.group(1), "USD"), match.group(2))

    # 2) Symbol-after (common in Europe): 19,99 €, 1290 Ft-style trailing symbol
    for match in _SYMBOL_AFTER_PRICE_RE.finditer(text):
        # Trailing symbol = European convention: 1.200 is a grouped thousand.
        add(
            match.start(),
            _SYMBOL_TO_CODE.get(match.group(2), "USD"),
            match.group(1),
            dot_grouping=True,
        )

    # 3) ISO code before or after the number: USD 19.99 / 19.99 EUR
    for match in _CODE_BEFORE_PRICE_RE.finditer(text):
        add(match.start(), match.group(1).upper(), match.group(2))
    for match in _CODE_AFTER_PRICE_RE.finditer(text):
        add(match.start(), match.group(2).upper(), match.group(1))

    # 4) Bare decimal labelled as price-like text. Only used as a last resort
    #    when no currency symbol or ISO code was found, so that an attribute like
    #    class="price" cannot shadow a real "$29.99" candidate.
    if not candidates:
        bare = _BARE_PRICE_RE.search(text)
        if bare:
            amount = _normalize_amount(bare.group(1))
            if amount:
                context = text[max(0, bare.start() - 64) : bare.start()].lower()
                candidates.append((bare.start(), amount, context))

    return sorted(candidates, key=lambda candidate: candidate[0])


_STOCK_SCHEMA_RE = re.compile(
    r"(?:OutOfStock|SoldOut|Discontinued|PreOrder|BackOrder|InStock|LimitedAvailability|OnlineOnly|InStoreOnly)",
    re.I,
)
_OUT_OF_STOCK_RE = re.compile(
    r"\b(?:out\s+of\s+stock|sold\s+out|(?:currently|temporarily)\s+unavailable|"
    r"no\s+longer\s+available|stock\s+exhausted|notify\s+(?:me\s+)?when\s+(?:back\s+)?in\s+stock)\b",
    re.I,
)
_PREORDER_RE = re.compile(r"\b(?:pre-?order|back-?order(?:ed)?)\b", re.I)
_IN_STOCK_RE = re.compile(
    r"\b(?:in\s+stock|add\s+to\s+(?:cart|bag|basket)|buy\s+now|available\s+now)\b",
    re.I,
)


def _classify_schema_availability(raw: str) -> str | None:
    m = _STOCK_SCHEMA_RE.search(raw or "")
    if not m:
        return None
    token = m.group(0).lower()
    if token in {"outofstock", "soldout", "discontinued"}:
        return "Out of stock"
    if token in {"preorder", "backorder"}:
        return "Pre-order"
    return "In stock"


def _classify_stock_text(text: str) -> str | None:
    if not text:
        return None
    if _OUT_OF_STOCK_RE.search(text):
        return "Out of stock"
    if _PREORDER_RE.search(text):
        return "Pre-order"
    if _IN_STOCK_RE.search(text):
        return "In stock"
    return None


def _is_product_type(raw_type: Any) -> bool:
    if isinstance(raw_type, str):
        return "product" in raw_type.lower()
    if isinstance(raw_type, list):
        return any(isinstance(t, str) and "product" in t.lower() for t in raw_type)
    return False


def _availability_from_offers(offers: Any) -> str | None:
    items = offers if isinstance(offers, list) else [offers]
    for item in items:
        if not isinstance(item, dict):
            continue
        avail = item.get("availability")
        if isinstance(avail, str):
            label = _classify_schema_availability(avail)
            if label:
                return label
    return None


def _extract_jsonld_availability(tree: HTMLParser) -> str | None:
    """Extract availability from the primary Product entity's offers in JSON-LD."""
    for script in tree.css('script[type*="ld+json"]'):
        raw_body = (script.text() or "").strip()
        if not raw_body or "availability" not in raw_body.lower():
            continue
        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, RecursionError):
            continue
        queue: deque[Any] = deque([payload])
        while queue:
            cur = queue.popleft()
            if isinstance(cur, list):
                queue.extend(cur)
                continue
            if not isinstance(cur, dict):
                continue
            if _is_product_type(cur.get("@type")) and "offers" in cur:
                label = _availability_from_offers(cur.get("offers"))
                if label:
                    return label
            if "@graph" in cur:
                queue.append(cur["@graph"])
            if "@type" not in cur and "offers" in cur:
                label = _availability_from_offers(cur.get("offers"))
                if label:
                    return label
    return None


def _extract_microdata_availability(roots: list[Any]) -> str | None:
    for root in roots:
        for node in root.css('[itemprop="availability"]'):
            for attr in ("href", "content", "value"):
                val = node.attributes.get(attr)
                if val:
                    label = _classify_schema_availability(val)
                    if label:
                        return label
    return None


def _closest_product_container(node: Any) -> Any | None:
    cur = getattr(node, "parent", None)
    while cur is not None:
        tag = getattr(cur, "tag", "") or ""
        if tag in {"body", "html"}:
            return None
        attrs = getattr(cur, "attributes", None) or {}
        itemtype = str(attrs.get("itemtype") or "")
        if "product" in itemtype.lower():
            return cur
        cur = getattr(cur, "parent", None)
    return None


def extract_price(
    html: str,
    *,
    css_selector: str | None = None,
    ignore_selectors: list[str] | None = None,
    track_stock: bool = False,
) -> str:
    """Best-effort price detection for ``product_price`` monitors.

    Searches the page for a currency symbol or ISO code next to an amount and
    returns a stable string such as ``"USD 19.99"``. When *track_stock* is True,
    appends detected availability (e.g. ``"USD 19.99 · In stock"``) or returns
    the availability status directly if a sold-out page hides the price.
    Raises :class:`ExtractionError` (code ``price_not_found``) when nothing matches.

    Hardening over the raw-regex version:

    * ``<script>``/``<style>``/``<noscript>``/``<template>`` and user
      ``ignore_selectors`` are decomposed first, so JSON-LD / dataLayer price
      blobs can no longer shadow the rendered price.
    * When ``css_selector`` is provided the search is scoped to those nodes
      (optional targeting, same field as other modes).
    * Amounts normalize across conventions: ``$19.99``, ``19,99 €``,
      ``€ 1.299,00``, ``USD 19.99`` and ``1200 JPY`` all work; grouping
      separators are stripped so hashes stay stable.
    """
    scoped_visible = ""
    full_visible = ""
    jsonld_stock: str | None = None
    microdata_stock: str | None = None
    product_container_stock: str | None = None
    selector = (css_selector or "").strip()
    try:
        tree = HTMLParser(html)
        _decompose_ignore_selectors(tree, ignore_selectors, strict=False)
        if track_stock:
            jsonld_stock = _extract_jsonld_availability(tree)
        for node in tree.css("script, style, noscript, template"):
            node.decompose()

        if selector:
            nodes = tree.css(selector)
            if not nodes:
                raise ExtractionError(
                    "price_not_found", f"Price selector matched nothing: {selector}"
                )
            scoped_visible = " ".join(t for n in nodes if (t := n.text(separator=" ", strip=True)))
            raw_nodes = " ".join(n.html or "" for n in nodes)
            text = f"{scoped_visible} {raw_nodes}".strip() if scoped_visible else raw_nodes
            if track_stock:
                microdata_stock = _extract_microdata_availability(nodes)
                prod_container = _closest_product_container(nodes[0])
                if prod_container is not None:
                    product_container_stock = _extract_microdata_availability(
                        [prod_container]
                    ) or _classify_stock_text(prod_container.text(separator=" ", strip=True))
        else:
            search_html = tree.html or html
            text = search_html
            body = tree.body
            if body is not None:
                # Prefer visible text; fall back to remaining HTML for meta tags.
                full_visible = body.text(separator=" ", strip=True)
                scoped_visible = full_visible
                text = f"{full_visible} {search_html}"
            if track_stock:
                microdata_stock = _extract_microdata_availability([tree])
    except ExtractionError:
        raise
    except Exception as exc:  # noqa: BLE001 - malformed HTML etc.
        raise ExtractionError("extraction_failed", f"Price scan failed: {exc}") from exc

    def _rank(context: str) -> int:
        # Use the label closest to the amount: "Was $99, final $49" must not
        # let the older "was" tag the second candidate as a compare-at price.
        now = max((m.end() for m in _CURRENT_PRICE_RE.finditer(context)), default=-1)
        was = max((m.end() for m in _COMPARE_AT_RE.finditer(context)), default=-1)
        if now >= 0 and now > was:
            return 0
        if was >= 0 and was > now:
            return 2
        return 1

    candidates = _price_candidates(text)

    stock_label: str | None = None
    if track_stock:
        if selector:
            stock_label = (
                microdata_stock
                or _classify_stock_text(scoped_visible)
                or product_container_stock
                or jsonld_stock
            )
        else:
            nearby_stock: str | None = None
            if candidates and full_visible:
                best_pos = min(candidates, key=lambda c: (_rank(c[2]), c[0]))[0]
                if best_pos < len(full_visible):
                    start = max(0, best_pos - 200)
                    end = min(len(full_visible), best_pos + 250)
                    nearby_stock = _classify_stock_text(full_visible[start:end])
            stock_label = (
                jsonld_stock
                or microdata_stock
                or nearby_stock
                or _classify_stock_text(full_visible)
            )

    if not candidates:
        if track_stock and stock_label is not None:
            return stock_label
        raise ExtractionError("price_not_found", "No price found on the page")

    # An explicit current-price label wins over a compare-at ("was") price;
    # without labels the first candidate in document order still wins.
    price = min(candidates, key=lambda c: (_rank(c[2]), c[0]))[1]
    if track_stock and stock_label is not None:
        return f"{price} · {stock_label}"
    return price
