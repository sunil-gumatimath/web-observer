"""Regression tests for HTTP/content monitor-mode review fixes."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas import MonitorCreate, MonitorUpdate
from app.services import extract as extract_mod
from app.services import readme as readme_mod
from app.services.extract import ExtractionError, extract_price
from app.services.fetcher import FetchError, FetchResult
from app.services.selector_preview import sanitize_preview_html
from app.services.structured import (
    diff_lists,
    extract_html_list,
    extract_json_field,
    items_from_normalized,
    list_to_normalized,
    parse_json_body,
    resolve_json_path,
)

# ---------------------------------------------------------------------------
# 1) product_price
# ---------------------------------------------------------------------------


def test_extract_price_missing_css_selector_does_not_fallback_to_page() -> None:
    html = "<html><body><div class='cross-sell'>$4.50</div></body></html>"
    with pytest.raises(ExtractionError) as exc:
        extract_price(html, css_selector="#main-price")
    assert exc.value.code == "price_not_found"


def test_extract_price_scoped_split_tags() -> None:
    html = (
        "<html><body>"
        "<div class='other'>$99.00</div>"
        "<div id='p'><span>$</span><span>19.99</span></div>"
        "</body></html>"
    )
    assert extract_price(html, css_selector="#p") == "USD 19.99"


def test_extract_price_scoped_attribute_fallback() -> None:
    html = '<html><head><meta itemprop="price" content="USD 29.50"></head></html>'
    assert extract_price(html, css_selector='meta[itemprop="price"]') == "USD 29.50"


def test_extract_price_bare_empty_normalize_no_unbound_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extract_mod, "_normalize_amount", lambda *a, **kw: "")
    with pytest.raises(ExtractionError) as exc:
        extract_price("<html><body><p>price 10</p></body></html>")
    assert exc.value.code == "price_not_found"


# ---------------------------------------------------------------------------
# 2) list_items & selector_preview
# ---------------------------------------------------------------------------


def test_extract_html_list_normalizes_multiline_items_for_roundtrip() -> None:
    html = "<ul><li>Line 1\nLine 2</li><li>Alpha<br>Beta</li></ul>"
    items = extract_html_list(html, "li")
    assert items == ["Line 1 Line 2", "Alpha Beta"]
    roundtrip = items_from_normalized(list_to_normalized(items))
    assert roundtrip == items
    assert diff_lists(roundtrip, items, mode="list_items").summary == "List unchanged"


def test_extract_html_list_strips_newlines_in_href() -> None:
    html = '<ul><li><a href="https://example.com/\npost">Post</a></li></ul>'
    items = extract_html_list(html, "li")
    assert items == ["[Post](https://example.com/post)"]


@pytest.mark.parametrize(
    "obfuscated",
    [
        "java\nscript:alert(1)",
        "\x01javascript:alert(1)",
        "\t  DaTa:text/html,<script>alert(1)</script>",
        "vb\rscript:msgbox(1)",
    ],
)
def test_sanitize_preview_html_neutralizes_obfuscated_schemes(obfuscated: str) -> None:
    html = f'<html><body><a href="{obfuscated}">click</a></body></html>'
    out = sanitize_preview_html(html, "https://example.com/")
    assert 'href="#"' in out
    assert "alert(1)" not in out


# ---------------------------------------------------------------------------
# 3) json_field
# ---------------------------------------------------------------------------


def test_resolve_json_path_numeric_dict_keys_and_negative_indices() -> None:
    data = {
        "200": {"ok": True},
        "items": [{"id": 10}, {"id": 20}, {"id": 30}],
    }
    assert resolve_json_path(data, "$.200.ok") is True
    assert resolve_json_path(data, "$.items[-1].id") == 30
    assert resolve_json_path([1, 2, 3], "$[-1]") == 3

    with pytest.raises(ExtractionError) as exc:
        resolve_json_path(data, "$.items[-5]")
    assert exc.value.code == "selector_not_found"


@pytest.mark.parametrize("payload", ['{"v": NaN}', '{"v": Infinity}', '{"v": -Infinity}'])
def test_parse_json_body_rejects_non_finite_constants(payload: str) -> None:
    with pytest.raises(ExtractionError) as exc:
        parse_json_body(payload)
    assert exc.value.code == "extraction_failed"


def test_parse_json_body_unwraps_playwright_pre_shell() -> None:
    html = (
        '<html><head><meta name="color-scheme" content="light dark"></head>'
        '<body><pre style="word-wrap: break-word;">{"data": {"price": 19.99}}</pre>'
        "</body></html>"
    )
    assert extract_json_field(html, "$.data.price") == "19.99"


def test_parse_json_body_does_not_unwrap_full_html_page_with_pre() -> None:
    html = '<html><body><h1>Error</h1><pre>{"ok": false}</pre></body></html>'
    with pytest.raises(ExtractionError) as exc:
        parse_json_body(html)
    assert exc.value.code == "extraction_failed"


# ---------------------------------------------------------------------------
# 4) readme schemas & fetch
# ---------------------------------------------------------------------------


def test_readme_update_allows_shorthand_when_mode_omitted() -> None:
    u1 = MonitorUpdate(url="vercel/next.js")
    assert u1.url == "vercel/next.js"

    u2 = MonitorUpdate(url="github.com/vercel/next.js")
    assert u2.url == "github.com/vercel/next.js"

    with pytest.raises(ValidationError):
        MonitorUpdate(url="vercel/next.js", mode="page_content")

    with pytest.raises(ValidationError):
        MonitorUpdate(url="github.com/onlyowner")


def test_readme_create_accepts_schemeless_github_url_only_for_readme() -> None:
    m = MonitorCreate(name="Docs", url="github.com/vercel/next.js", mode="readme")
    assert m.url == "github.com/vercel/next.js"

    with pytest.raises(ValidationError):
        MonitorCreate(name="Page", url="github.com/vercel/next.js", mode="page_content")


def test_readme_api_429_counts_as_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_fetch(url: str, **kwargs: object) -> FetchResult:
        if "api.github.com" in url:
            return FetchResult(
                final_url=url,
                status_code=429,
                content=b"{}",
                text="{}",
                content_type="application/json",
                latency_ms=5,
            )
        raise FetchError("http_error", f"HTTP 404 for {url}")

    monkeypatch.setattr(readme_mod, "fetch_url", fake_fetch)
    with pytest.raises(ExtractionError) as exc:
        readme_mod.fetch_readme_text("owner/repo")
    assert exc.value.code == "readme_not_found"
    assert "rate limit" in str(exc.value).lower()


def test_readme_propagates_response_too_large_from_api_and_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_api_too_large(url: str, **kwargs: object) -> FetchResult:
        raise FetchError("response_too_large", "Response size exceeds limit 1024")

    monkeypatch.setattr(readme_mod, "fetch_url", fake_api_too_large)
    with pytest.raises(FetchError) as exc1:
        readme_mod.fetch_readme_text("owner/repo", max_response_bytes=1024)
    assert exc1.value.code == "response_too_large"

    def fake_raw_too_large(url: str, **kwargs: object) -> FetchResult:
        if "api.github.com" in url:
            return FetchResult(
                final_url=url,
                status_code=404,
                content=b"",
                text="",
                content_type="application/json",
                latency_ms=1,
            )
        raise FetchError("response_too_large", "Response size exceeds limit 1024")

    monkeypatch.setattr(readme_mod, "fetch_url", fake_raw_too_large)
    with pytest.raises(FetchError) as exc2:
        readme_mod.fetch_readme_text("owner/repo", max_response_bytes=1024)
    assert exc2.value.code == "response_too_large"
