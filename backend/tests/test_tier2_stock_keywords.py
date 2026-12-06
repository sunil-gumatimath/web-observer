"""TDD tests for Tier 2.1: product stock tracking and simple keyword rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.models.entities import Monitor
from app.schemas import MonitorCreate
from app.services.conditional import parse_monitor_value, should_alert
from app.services.extract import ExtractionError, extract_price
from app.services.fetcher import FetchResult
from app.services.pipeline import extract_normalized


def _mon(**kw) -> SimpleNamespace:
    base = {"mode": "page_content", "alert_config": None}
    base.update(kw)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------------------
# Product stock / availability extraction
# ---------------------------------------------------------------------------


def test_extract_price_default_keeps_price_only() -> None:
    html = "<html><body><div>$49.99</div><button>Sold Out</button></body></html>"
    assert extract_price(html) == "USD 49.99"


def test_extract_price_with_track_stock_detects_in_and_out_of_stock() -> None:
    in_stock_html = "<html><body><span>$49.99</span><button>Add to Cart</button></body></html>"
    sold_out_html = "<html><body><span>$49.99</span><button>Sold Out</button></body></html>"
    preorder_html = "<html><body><span>$49.99</span><span>Pre-order now</span></body></html>"

    assert extract_price(in_stock_html, track_stock=True) == "USD 49.99 · In stock"
    assert extract_price(sold_out_html, track_stock=True) == "USD 49.99 · Out of stock"
    assert extract_price(preorder_html, track_stock=True) == "USD 49.99 · Pre-order"


def test_extract_price_with_track_stock_reads_schema_org_jsonld_and_microdata() -> None:
    jsonld_html = """
    <html><head>
      <script type="application/ld+json">
        {"@type": "Product", "offers": {"price": "29.00", "availability": "https://schema.org/OutOfStock"}}
      </script>
    </head><body><div class="p">$29.00</div></body></html>
    """
    assert extract_price(jsonld_html, track_stock=True) == "USD 29.00 · Out of stock"

    micro_html = """
    <html><body>
      <span class="p">€19.00</span>
      <link itemprop="availability" href="http://schema.org/InStock" />
    </body></html>
    """
    assert extract_price(micro_html, track_stock=True) == "EUR 19.00 · In stock"


def test_extract_price_with_track_stock_allows_sold_out_without_price() -> None:
    html = "<html><body><div id='buy'>Currently unavailable</div></body></html>"
    assert extract_price(html, track_stock=True) == "Out of stock"

    # When neither price nor availability exists, still fails cleanly
    with pytest.raises(ExtractionError) as exc:
        extract_price("<html><body>Hello world</body></html>", track_stock=True)
    assert exc.value.code == "price_not_found"


def test_pipeline_product_price_uses_track_stock_flag() -> None:
    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Shoes",
        url="https://shop.example/shoes",
        mode="product_price",
        alert_config={"track_stock": True},
        next_run_at=datetime.now(UTC),
    )
    html = "<html><body><span class='price'>$120.00</span><div>Out of stock</div></body></html>"
    res = FetchResult(
        final_url=mon.url,
        status_code=200,
        content=html.encode(),
        text=html,
        content_type="text/html",
        latency_ms=10,
    )
    normalized, items = extract_normalized(mon, res)
    assert items is None
    assert normalized == "USD 120.00 · Out of stock"


def test_parse_monitor_value_and_percent_change_with_stock_status() -> None:
    assert parse_monitor_value("USD 49.99 · In stock", "product_price") == 49.99
    assert parse_monitor_value("Out of stock", "product_price") is None

    # A stock flip at the same price should NOT be suppressed by percent_change
    mon = _mon(mode="product_price", alert_config={"track_stock": True, "percent_change": 5})
    ok, reason = should_alert(mon, "USD 49.99 · Out of stock", "USD 49.99 · In stock")
    assert (ok, reason) == (True, None)

    # Same stock and same tiny price move IS suppressed
    ok2, reason2 = should_alert(mon, "USD 49.99 · In stock", "USD 50.00 · In stock")
    assert ok2 is False
    assert reason2 is not None


# ---------------------------------------------------------------------------
# Simple keyword presence rules + alert_config validation
# ---------------------------------------------------------------------------


def test_alert_config_validates_track_stock_and_keyword_fields() -> None:
    m = MonitorCreate(
        name="Stock watch",
        url="https://shop.example/item",
        mode="product_price",
        alert_config={
            "track_stock": True,
            "keyword_must_include": "in stock, pre-order",
            "keyword_must_exclude": "refurbished",
        },
    )
    assert m.alert_config is not None
    assert m.alert_config["track_stock"] is True

    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Bad track_stock",
            url="https://shop.example/item",
            mode="product_price",
            alert_config={"track_stock": "yes"},
        )

    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Empty keyword",
            url="https://example.com",
            mode="page_content",
            alert_config={"keyword_must_include": "   "},
        )


def test_should_alert_keyword_include_and_exclude() -> None:
    m_inc = _mon(alert_config={"keyword_must_include": "CVE-2026, critical advisory"})
    ok, _ = should_alert(m_inc, "old notes", "New Critical Advisory published today")
    assert ok is True

    ok2, reason2 = should_alert(m_inc, "old notes", "Minor typo fixed in footer")
    assert ok2 is False
    assert "keyword" in (reason2 or "").lower()

    m_exc = _mon(alert_config={"keyword_must_exclude": "beta, draft"})
    ok3, reason3 = should_alert(m_exc, "old", "Release 2.0 (beta)")
    assert ok3 is False
    assert "beta" in (reason3 or "").lower()

    ok4, _ = should_alert(m_exc, "old", "Release 2.0 GA")
    assert ok4 is True
