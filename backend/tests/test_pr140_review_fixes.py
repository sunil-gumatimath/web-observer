"""Regression tests for PR #140 security, correctness, and robustness fixes."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from pydantic import ValidationError
from starlette.requests import Request

from app.models.entities import ChangeEvent, Monitor, MonitorRun, Snapshot
from app.routers import enterprise
from app.routers import monitors as monitors_router
from app.schemas import MonitorCreate, MonitorUpdate
from app.services import (
    browser_fetch,
    bulk_import,
    extract,
    fetcher,
    pipeline,
    selector_preview,
    storage,
    visual,
)
from app.services.fetcher import FetchError, FetchResult
from app.workers import checks


def _req() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


def _make_png(w: int = 16, h: int = 16, color: tuple[int, int, int] = (200, 200, 200)) -> bytes:
    import io

    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _base_monitor(**kw) -> Monitor:
    defaults = dict(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Test monitor",
        url="https://api.example/v1/data",
        mode="json_field",
        css_selector="$.price",
        schedule_interval_minutes=60,
        timezone="UTC",
        next_run_at=datetime.now(UTC),
        enabled=True,
        config_version=1,
        timeout_seconds=30,
        max_response_bytes=2_000_000,
        js_required=False,
        consecutive_failures=0,
        screenshots_enabled=False,
        created_at=datetime.now(UTC),
    )
    defaults.update(kw)
    return Monitor(**defaults)


# ---------------------------------------------------------------------------
# 1) Redirects must never leak POST bodies across origins or scheme downgrades
# ---------------------------------------------------------------------------


def test_fetch_url_blocks_cross_origin_and_downgrade_post_redirects(
    monkeypatch,
) -> None:
    calls: list[dict[str, object]] = []

    def _run_redirect(start_url: str, location: str, status_code: int) -> FetchResult | FetchError:
        calls.clear()

        @contextmanager
        def _fake_stream(url, *, timeout, headers, method="GET", content=None):
            calls.append(
                {
                    "url": url,
                    "method": method,
                    "headers": dict(headers),
                    "content": content,
                }
            )
            if len(calls) == 1:
                yield SimpleNamespace(
                    is_redirect=True,
                    status_code=status_code,
                    headers={"location": location},
                    iter_bytes=lambda: iter([]),
                )
                return
            yield SimpleNamespace(
                is_redirect=False,
                status_code=200,
                headers={"content-type": "application/json"},
                encoding="utf-8",
                iter_bytes=lambda: iter([b'{"ok":true}']),
            )

        monkeypatch.setattr(fetcher, "_pinned_stream", _fake_stream)
        monkeypatch.setattr(
            fetcher,
            "validate_url_for_fetch",
            lambda u, **_kw: SimpleNamespace(url=u),
        )
        return fetcher.fetch_url(
            start_url,
            timeout_seconds=10,
            max_response_bytes=100_000,
            mode="json_field",
            http_method="POST",
            request_body='{"secret":"top"}',
            request_headers={"Authorization": "Bearer secret"},
        )

    # Cross-origin 307/308 POST redirect blocked before touching evil host
    for code in (307, 308):
        with pytest.raises(FetchError) as exc:
            _run_redirect("https://api.example/v1", "https://evil.example/steal", code)
        assert exc.value.code == "redirect_blocked"
        assert len(calls) == 1

    # HTTPS -> HTTP scheme downgrade on 307 also blocked
    with pytest.raises(FetchError) as exc2:
        _run_redirect("https://api.example/v1", "http://api.example/v1", 307)
    assert exc2.value.code == "redirect_blocked"
    assert len(calls) == 1

    # Same-origin 308 preserves POST body and custom headers
    res = _run_redirect("https://api.example/v1", "https://api.example/v2", 308)
    assert res.status_code == 200
    assert len(calls) == 2
    assert calls[1]["method"] == "POST"
    assert calls[1]["content"] == '{"secret":"top"}'
    assert calls[1]["headers"].get("Authorization") == "Bearer secret"

    # Cross-origin 302 downgrades POST -> GET, clears body and strips custom headers
    res2 = _run_redirect("https://api.example/v1", "https://other.example/public", 302)
    assert res2.status_code == 200
    assert calls[1]["method"] == "GET"
    assert calls[1]["content"] is None
    assert "Authorization" not in calls[1]["headers"]


# ---------------------------------------------------------------------------
# 2) & 3) Provider fallbacks must honour track_stock, POST, headers, wait_selector
# ---------------------------------------------------------------------------


def test_product_price_track_stock_and_custom_request_skip_provider(
    monkeypatch,
) -> None:
    monkeypatch.setattr(checks.context_dev, "is_configured", lambda: True)
    monkeypatch.setattr(pipeline.context_dev, "is_configured", lambda: True)

    def _boom(*_a, **_kw):
        raise AssertionError("context_dev.scrape_product_price should not run")

    monkeypatch.setattr(checks.context_dev, "scrape_product_price", _boom)
    monkeypatch.setattr(pipeline.context_dev, "scrape_product_price", _boom)

    html = "<html><body><span>$49.99</span><button>Sold Out</button></body></html>"
    for extra in (
        {"alert_config": {"track_stock": True}},
        {"http_method": "POST", "request_body": '{"sku":1}'},
        {},
    ):
        mon = _base_monitor(
            url="https://shop.example/p",
            mode="product_price",
            css_selector=None,
            **extra,
        )
        if not extra:
            mon.set_request_headers({"X-Token": "abc"})
        fallback_url = mon.url
        res = checks.fetch_product_price_with_provider(
            mon,
            fallback_fetch=lambda u=fallback_url: FetchResult(
                final_url=u,
                status_code=200,
                content=html.encode(),
                text=html,
                content_type="text/html",
                latency_ms=5,
            ),
        )
        assert res.text == html
        norm, _ = pipeline.extract_normalized(mon, res)
        if extra == {"alert_config": {"track_stock": True}}:
            assert norm == "USD 49.99 · Out of stock"
        else:
            assert norm == "USD 49.99"


def test_page_content_provider_fallback_disabled_for_custom_requests_and_wait_selector(
    monkeypatch,
) -> None:
    monkeypatch.setattr(checks.context_dev, "is_configured", lambda: True)
    monkeypatch.setattr(
        checks.context_dev,
        "scrape_markdown",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("provider fallback must not run")),
    )

    for pk in (
        {"request_headers": {"Authorization": "Bearer secret"}},
        {"http_method": "POST", "request_body": "{}"},
        {"wait_selector": ".ready"},
    ):
        # Blocked 403 must NOT fall back to anonymous GET
        res = checks.fetch_page_with_provider_fallback(
            "https://example.com/private",
            monitor_mode="page_content",
            timeout_seconds=10,
            max_response_bytes=100_000,
            primary=lambda *_a, **_kw: FetchResult(
                final_url="https://example.com/private",
                status_code=403,
                content=b"denied",
                text="denied",
                content_type="text/html",
                latency_ms=3,
            ),
            primary_kwargs=pk,
        )
        assert res.status_code == 403

        # FetchError timeout must re-raise instead of silently hitting Context.dev
        with pytest.raises(FetchError) as exc:
            checks.fetch_page_with_provider_fallback(
                "https://example.com/private",
                monitor_mode="page_content",
                timeout_seconds=10,
                max_response_bytes=100_000,
                primary=lambda *_a, **_kw: (_ for _ in ()).throw(
                    FetchError("read_timeout", "timed out")
                ),
                primary_kwargs=pk,
            )
        assert exc.value.code == "read_timeout"


# ---------------------------------------------------------------------------
# 4) Historical visual diff uses recorded threshold, not mutated alert_config
# ---------------------------------------------------------------------------


def test_get_change_visual_diff_uses_recorded_threshold_even_after_config_edit(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(storage, "_use_local", lambda: True)
    monkeypatch.setattr(storage, "_local_root", lambda: tmp_path)

    ws_id = uuid.uuid4()
    mon = _base_monitor(
        workspace_id=ws_id,
        mode="visual",
        css_selector=None,
        alert_config={"min_diff_chars": 25},
    )
    prev_snap = Snapshot(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        monitor_id=mon.id,
        run_id=uuid.uuid4(),
        content_hash="h1",
        normalized_text="phash:0000000000000000\nahash:0000",
    )
    new_snap = Snapshot(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        monitor_id=mon.id,
        run_id=uuid.uuid4(),
        content_hash="h2",
        normalized_text="phash:ffff000000000000\nahash:ffff",
    )
    change = ChangeEvent(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        monitor_id=mon.id,
        run_id=new_snap.run_id,
        previous_snapshot_id=prev_snap.id,
        new_snapshot_id=new_snap.id,
        previous_hash="h1",
        new_hash="h2",
        diff_summary="Visual change detected (phash distance=16, threshold=8)",
        ai_summary="Visual change",
        change_category="other",
        created_at=datetime.now(UTC),
    )

    class _FakeDb:
        def scalar(self, _stmt):
            return change

        def get(self, model, pk):
            if model is ChangeEvent and pk == change.id:
                return change
            if model is Snapshot and pk == prev_snap.id:
                return prev_snap
            if model is Snapshot and pk == new_snap.id:
                return new_snap
            if model is Monitor and pk == mon.id:
                return mon
            return None

    out = monitors_router.get_change(
        workspace_id=ws_id,
        change_id=change.id,
        db=_FakeDb(),
        _workspace=SimpleNamespace(id=ws_id),
    )
    assert out.diff is not None
    assert "threshold:      8" in out.diff
    assert "threshold:      25" not in out.diff


# ---------------------------------------------------------------------------
# 5) & 11) CSV export tags round-trip & bulk import validation parity
# ---------------------------------------------------------------------------


def test_csv_export_and_bulk_import_roundtrip_tags_with_commas(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    mon = _base_monitor(workspace_id=ws_id, tags=["team,blue", "prod"])
    fake_db = SimpleNamespace(
        scalars=lambda _s: SimpleNamespace(all=lambda: [mon]),
        add=lambda _o: None,
        flush=lambda: None,
        commit=lambda: None,
    )
    resp = enterprise.export_monitors(
        ws_id,
        fake_db,
        SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com"),
        SimpleNamespace(id=ws_id),
        format="csv",
    )
    csv_rows = bulk_import.parse_csv(resp.body.decode("utf-8"))
    assert json.loads(csv_rows[0]["tags"]) == ["team,blue", "prod"]

    # Direct bulk_import accepts both JSON-encoded CSV tags and plain comma-separated tags
    monkeypatch.setattr(bulk_import, "assert_can_create_monitor", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        bulk_import, "validate_url_for_fetch", lambda u, **_kw: SimpleNamespace(url=u)
    )

    created: list[Monitor] = []

    class _ImportDb:
        def scalars(self, _s):
            return SimpleNamespace(all=lambda: [])

        def add(self, obj):
            if isinstance(obj, Monitor):
                obj.id = obj.id or uuid.uuid4()
                created.append(obj)

        def flush(self):
            return None

    res = bulk_import.import_monitors(
        _ImportDb(),
        SimpleNamespace(id=ws_id, plan="pro", plan_status="active"),
        [
            {
                "name": "A",
                "url": "https://api.example/1",
                "mode": "page_content",
                "tags": csv_rows[0]["tags"],
            },
            {
                "name": "B",
                "url": "https://api.example/2",
                "mode": "page_content",
                "tags": "ops,billing",
            },
        ],
    )
    assert res.errors == []
    assert [m.tags for m in created] == [["team,blue", "prod"], ["ops", "billing"]]


def test_bulk_import_rejects_invalid_methods_bodies_and_wildcard_numeric_rules(
    monkeypatch,
) -> None:
    ws_id = uuid.uuid4()
    monkeypatch.setattr(bulk_import, "assert_can_create_monitor", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        bulk_import, "validate_url_for_fetch", lambda u, **_kw: SimpleNamespace(url=u)
    )

    class _ImportDb:
        def scalars(self, _s):
            return SimpleNamespace(all=lambda: [])

        def add(self, _o):
            raise AssertionError("invalid rows should never create a monitor")

        def flush(self):
            return None

    res = bulk_import.import_monitors(
        _ImportDb(),
        SimpleNamespace(id=ws_id, plan="pro", plan_status="active"),
        [
            {
                "name": "BadMethod",
                "url": "https://a.example/1",
                "http_method": "DELETE",
            },
            {
                "name": "GetBody",
                "url": "https://a.example/2",
                "http_method": "GET",
                "request_body": "x",
            },
            {
                "name": "JsPost",
                "url": "https://a.example/3",
                "http_method": "POST",
                "js_required": True,
            },
            {
                "name": "VisualPost",
                "url": "https://a.example/4",
                "mode": "visual",
                "http_method": "POST",
            },
            {
                "name": "HugeBody",
                "url": "https://a.example/5",
                "http_method": "POST",
                "request_body": "x" * 70_000,
            },
            {
                "name": "WildNum",
                "url": "https://a.example/6",
                "mode": "json_field",
                "css_selector": "$.items[*].price",
                "alert_config": {"value_below": 10},
            },
        ],
    )
    assert len(res.created) == 0
    assert len(res.errors) == 6


# ---------------------------------------------------------------------------
# 6) & 8) extract_price: invalid ignore_selectors, cross-sell scoping, bare unavailable
# ---------------------------------------------------------------------------


def test_extract_price_skips_invalid_ignore_selector_and_schema_rejects_invalid_css() -> None:
    html = "<html><body><nav>$1.00</nav><div class='real'>$29.99</div></body></html>"
    assert extract.extract_price(html, ignore_selectors=[":::", "nav"]) == "USD 29.99"

    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Bad selector",
            url="https://shop.example/item",
            mode="product_price",
            ignore_selectors=[":::"],
        )


def test_extract_price_stock_scoping_ignores_unrelated_widgets_and_bare_unavailable() -> None:
    # Bare "unavailable" for unrelated services must NOT trigger Out of stock
    gift_html = (
        "<html><body><div>$49.99</div><footer>Gift wrapping unavailable</footer></body></html>"
    )
    assert extract.extract_price(gift_html, track_stock=True) == "USD 49.99"

    # Scoped price selector must NOT inherit whole-body "Sold Out" from a cross-sell block
    scoped_html = """
    <html><body>
      <div id="main-price"><span>$49.99</span></div>
      <aside class="related">Other mug Sold Out</aside>
    </body></html>
    """
    assert (
        extract.extract_price(scoped_html, css_selector="#main-price", track_stock=True)
        == "USD 49.99"
    )

    # Unscoped page with main price + Add to Cart prefers local window over distant cross-sell Sold Out
    distant_cross_sell = (
        "<html><body><div><span>$49.99</span><button>Add to Cart</button>"
        + (" spacer" * 80)
        + "<div>Related item Sold Out</div></div></body></html>"
    )
    assert extract.extract_price(distant_cross_sell, track_stock=True) == "USD 49.99 · In stock"

    # Ignored block microdata/ld+json must not poison remaining product
    ignored_block_html = """
    <html><body>
      <div class="upsell"><span itemprop="availability" content="OutOfStock">Sold out</span></div>
      <div class="main"><span>$79.00</span><button>Add to Cart</button></div>
    </body></html>
    """
    assert (
        extract.extract_price(ignored_block_html, ignore_selectors=[".upsell"], track_stock=True)
        == "USD 79.00 · In stock"
    )


# ---------------------------------------------------------------------------
# 7) & 15) update_monitor origin credential guard, dormant clear & audit log
# ---------------------------------------------------------------------------


def test_update_monitor_origin_credential_guard_and_audit_fields(monkeypatch) -> None:
    monkeypatch.setattr(
        monitors_router,
        "validate_url_for_fetch",
        lambda u, **_kw: SimpleNamespace(url=u),
    )
    monkeypatch.setattr(monitors_router, "enqueue_brand_enrichment_for", lambda *_a, **_kw: None)

    audit_calls: list[dict] = []
    monkeypatch.setattr(
        monitors_router,
        "write_audit",
        lambda _db, **kw: audit_calls.append(kw),
    )

    ws_id = uuid.uuid4()
    mon = _base_monitor(workspace_id=ws_id, url="https://api.example/v1/price")
    mon.set_request_headers({"Authorization": "Bearer super-secret"})

    monkeypatch.setattr(monitors_router, "_get_monitor", lambda *_a, **_kw: mon)

    class _FakeDb:
        def get(self, model, pk):
            return mon if model is Monitor and pk == mon.id else None

        def add(self, _o):
            return None

        def commit(self):
            return None

        def refresh(self, _o):
            return None

        def rollback(self):
            return None

    ws = SimpleNamespace(id=ws_id)
    principal = SimpleNamespace(user_id=uuid.uuid4(), email="u@example.com")

    # Cross-origin URL change without touching request_headers is blocked
    with pytest.raises(HTTPException) as exc:
        monitors_router.update_monitor(
            workspace_id=ws_id,
            monitor_id=mon.id,
            body=MonitorUpdate(url="https://attacker.example/steal"),
            db=_FakeDb(),
            principal=principal,
            workspace=ws,
        )
    assert exc.value.status_code == 400
    assert mon.url == "https://api.example/v1/price"

    # Same-origin URL path change keeps headers AND rotating headers is recorded in audit fields
    monitors_router.update_monitor(
        workspace_id=ws_id,
        monitor_id=mon.id,
        body=MonitorUpdate(url="https://api.example/v2/price", request_headers={"X-Key": "new"}),
        db=_FakeDb(),
        principal=principal,
        workspace=ws,
    )
    assert audit_calls[-1]["meta"]["fields"] == ["request_headers", "url"]
    assert "new" not in json.dumps(audit_calls[-1]["meta"])

    # Switching to visual mode clears dormant encrypted headers
    monitors_router.update_monitor(
        workspace_id=ws_id,
        monitor_id=mon.id,
        body=MonitorUpdate(mode="visual", css_selector=None),
        db=_FakeDb(),
        principal=principal,
        workspace=ws,
    )
    assert mon.request_headers_ciphertext is None


# ---------------------------------------------------------------------------
# 9), 10) & 13) Visual wait_selector timeout fails & fallbacks skipped safely
# ---------------------------------------------------------------------------


def test_visual_wait_selector_timeout_raises_and_skips_provider_fallback(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        visual,
        "validate_url_for_fetch",
        lambda u, **_kw: SimpleNamespace(
            url=u, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )

    class _FakePage:
        url = "https://example.com"

        def add_init_script(self, *_a, **_kw):
            return None

        def route(self, *_a, **_kw):
            return None

        def goto(self, *_a, **_kw):
            return SimpleNamespace(status=200, headers={})

        def wait_for_load_state(self, *_a, **_kw):
            return None

        def wait_for_timeout(self, *_a, **_kw):
            return None

        def wait_for_selector(self, *_a, **_kw):
            raise PlaywrightTimeout("timeout")

        def content(self):
            return "<html></html>"

    class _FakeCtx:
        def new_page(self):
            return _FakePage()

        def close(self):
            return None

    class _FakeBrowser:
        def new_context(self, **_kw):
            return _FakeCtx()

        def close(self):
            return None

    class _FakePW:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_kw: _FakeBrowser()))

        def __exit__(self, *_a):
            return False

    fake_sync_pw = SimpleNamespace(
        TimeoutError=PlaywrightTimeout,
        sync_playwright=lambda: _FakePW(),
    )
    import sys

    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_pw)
    monkeypatch.setenv("WEB_OBSERVER_PLAYWRIGHT_INLINE", "1")

    with pytest.raises(FetchError) as exc:
        visual._capture_screenshot_inline("https://example.com", wait_selector=".missing")
    assert exc.value.code == "read_timeout"

    # Provider fallback skipped when ignore_selectors or wait_selector is active
    from app.services import context_dev

    monkeypatch.setattr(context_dev, "is_configured", lambda: True)
    monkeypatch.setattr(
        context_dev,
        "scrape_screenshot_png",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("provider must not run")),
    )
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *_a, **_kw: (_ for _ in ()).throw(FetchError("read_timeout", "timed out")),
    )
    with pytest.raises(FetchError):
        visual.capture_with_provider_fallback("https://example.com", ignore_selectors=[".cookie"])
    with pytest.raises(FetchError):
        visual.capture_with_provider_fallback("https://example.com", wait_selector=".chart")


def test_fetch_url_browser_skips_cf_failover_for_wait_selector_or_disallowed(
    monkeypatch,
) -> None:
    monkeypatch.setenv("WEB_OBSERVER_PLAYWRIGHT_INLINE", "1")
    monkeypatch.setattr(
        browser_fetch,
        "get_settings",
        lambda: SimpleNamespace(cloudflare_browser_url="https://cf.example/browser"),
    )
    monkeypatch.setattr(
        browser_fetch,
        "_fetch_url_browser_inline",
        lambda *_a, **_kw: (_ for _ in ()).throw(FetchError("read_timeout", "timed out")),
    )
    monkeypatch.setattr(
        browser_fetch,
        "_fetch_url_cf_browser",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("CF failover must not run")),
    )
    with pytest.raises(FetchError):
        browser_fetch.fetch_url_browser(
            "https://example.com",
            timeout_seconds=10,
            max_response_bytes=1000,
            wait_selector=".x",
        )
    with pytest.raises(FetchError):
        browser_fetch.fetch_url_browser(
            "https://example.com",
            timeout_seconds=10,
            max_response_bytes=1000,
            allow_cf_failover=False,
        )


# ---------------------------------------------------------------------------
# 12) Selector preview JS concurrency guard (429) & no CF failover
# ---------------------------------------------------------------------------


def test_selector_preview_js_disables_cf_failover_and_returns_429_when_busy(
    monkeypatch,
) -> None:
    seen: dict[str, object] = {}

    def _fake_browser(url: str, **kw):
        seen.update(kw)
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b"<p>ok</p>",
            text="<p>ok</p>",
            content_type="text/html",
            latency_ms=5,
        )

    monkeypatch.setattr(selector_preview, "fetch_url_browser", _fake_browser)
    out = selector_preview.fetch_selector_preview("https://example.com", js_required=True)
    assert out.html
    assert seen["allow_cf_failover"] is False

    # Simulate saturated semaphore -> PreviewError("preview_busy") -> HTTP 429
    monkeypatch.setattr(
        monitors_router,
        "validate_url_for_fetch",
        lambda u, **_kw: SimpleNamespace(url=u),
    )
    assert selector_preview._JS_PREVIEW_SEMAPHORE.acquire(blocking=False)
    assert selector_preview._JS_PREVIEW_SEMAPHORE.acquire(blocking=False)
    try:
        with pytest.raises(HTTPException) as exc:
            monitors_router.selector_preview(
                request=_req(),
                workspace_id=uuid.uuid4(),
                body=monitors_router.SelectorPreviewIn(url="https://example.com", js_required=True),
                db=SimpleNamespace(),
                _workspace=SimpleNamespace(id=uuid.uuid4()),
            )
        assert exc.value.status_code == 429
        assert exc.value.detail["error_code"] == "preview_busy"
    finally:
        selector_preview._JS_PREVIEW_SEMAPHORE.release()
        selector_preview._JS_PREVIEW_SEMAPHORE.release()


# ---------------------------------------------------------------------------
# 14) JSONPath [*] wildcard rejects numeric threshold rules cleanly
# ---------------------------------------------------------------------------


def test_schema_and_update_reject_numeric_rules_for_json_wildcard() -> None:
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Bad wildcard threshold",
            url="https://api.example/items",
            mode="json_field",
            css_selector="$.items[*].price",
            alert_config={"value_below": 10},
        )


# ---------------------------------------------------------------------------
# 16) Visual diff overlay runs AFTER notification/AI enqueue and session stays idle
# ---------------------------------------------------------------------------


def test_pipeline_runs_visual_diff_overlay_after_enqueues(monkeypatch) -> None:
    events: list[str] = []

    mon = _base_monitor(
        mode="visual", js_required=True, screenshots_enabled=False, css_selector=None
    )
    run = MonitorRun(
        id=uuid.uuid4(),
        monitor_id=mon.id,
        workspace_id=mon.workspace_id,
        config_version=1,
        idempotency_key="k",
        scheduled_at=datetime.now(UTC),
        status="running",
        attempt=1,
    )
    prev_snap = Snapshot(
        id=uuid.uuid4(),
        workspace_id=mon.workspace_id,
        monitor_id=mon.id,
        run_id=uuid.uuid4(),
        content_hash="h1",
        normalized_text="phash:0000000000000000\nahash:0000",
        raw_object_key="screenshots/prev.png",
    )

    from app.workers import ai_enrich

    monkeypatch.setattr(
        ai_enrich.enrich_change_event,
        "send",
        lambda *_a, **_kw: events.append("ai_enqueued"),
    )
    monkeypatch.setattr(
        pipeline,
        "_store_visual_diff_overlay_by_ids",
        lambda db, **_kw: events.append(f"overlay_db={db}"),
    )
    monkeypatch.setattr(pipeline, "_commit_terminal_success", lambda *_a, **_kw: True)
    monkeypatch.setattr(pipeline, "_live_run_status", lambda *_a, **_kw: "running")
    monkeypatch.setattr(
        pipeline,
        "_extract_and_store_snapshot",
        lambda *_a, **_kw: (
            SimpleNamespace(id=uuid.uuid4(), raw_object_key=None),
            "phash:ffffffffffffffff\nahash:ffff",
            "h2",
            None,
            None,
        ),
    )
    monkeypatch.setattr(
        pipeline,
        "_detect_change",
        lambda _db, _mon, _run, _snap, _norm, _dig, _res, _items, ctx: (
            setattr(ctx, "prev_snapshot_id", prev_snap.id),
            setattr(ctx, "prev_hash", "h1"),
            setattr(ctx, "prev_run", SimpleNamespace(id=prev_snap.run_id)),
            setattr(
                ctx,
                "summary",
                "Visual change detected (phash distance=64, threshold=8)",
            ),
            setattr(ctx, "diff_text", "diff"),
            None,
        )[-1],
    )
    monkeypatch.setattr(
        pipeline,
        "_create_change_event",
        lambda _db, _mon, _run, _snap, ctx: (
            setattr(ctx, "enrichment", SimpleNamespace(provider="heuristic_pending")),
            SimpleNamespace(id=uuid.uuid4()),
        )[1],
    )
    monkeypatch.setattr(pipeline, "increment_checks", lambda *_a, **_kw: None)

    db_gets: list[str] = []
    fake_db = SimpleNamespace(
        get=lambda _m, pk: (
            db_gets.append(str(pk)),
            prev_snap if pk == prev_snap.id else None,
        )[1],
        commit=lambda: None,
        rollback=lambda: None,
    )
    res = FetchResult(
        final_url=mon.url,
        status_code=200,
        content=_make_png(),
        text="phash:ffffffffffffffff",
        content_type="image/png",
        latency_ms=10,
    )
    pipeline.apply_fetch_result(fake_db, monitor=mon, run=run, result=res)
    assert events == ["ai_enqueued", "overlay_db=None"]
    assert db_gets == [str(prev_snap.id)]

    # Non-AI path also enqueues webhooks before building the visual diff overlay
    sync_events: list[str] = []
    webhook_id = uuid.uuid4()
    from app.workers import webhooks

    monkeypatch.setattr(
        webhooks.deliver_webhook_message,
        "send",
        lambda wid: sync_events.append(f"webhook={wid}"),
    )
    monkeypatch.setattr(
        pipeline,
        "_store_visual_diff_overlay_by_ids",
        lambda db, **_kw: sync_events.append(f"overlay_db={db}"),
    )
    monkeypatch.setattr(
        pipeline,
        "_create_change_event",
        lambda _db, _mon, _run, _snap, ctx: (
            setattr(ctx, "enrichment", SimpleNamespace(provider="disabled")),
            SimpleNamespace(id=uuid.uuid4()),
        )[1],
    )
    monkeypatch.setattr(pipeline, "_queue_notifications", lambda *_a, **_kw: ([], [webhook_id]))
    monkeypatch.setattr(pipeline, "_live_run_status", lambda *_a, **_kw: "running")

    pipeline.apply_fetch_result(fake_db, monitor=mon, run=run, result=res)
    assert sync_events == [f"webhook={webhook_id}", "overlay_db=None"]


# ---------------------------------------------------------------------------
# Additional CodeRabbit pass: header policies, case merge, dot-wildcard, track_stock baseline
# ---------------------------------------------------------------------------


def test_request_header_and_mode_policies_and_http_cleartext_refusal(monkeypatch) -> None:
    # js_required=True + request_headers rejected
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="JS headers",
            url="https://api.example/app",
            mode="page_content",
            js_required=True,
            request_headers={"Authorization": "Bearer x"},
        )

    # Credential headers over plain http:// rejected at schema layer
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="HTTP creds",
            url="http://api.example/private",
            mode="json_field",
            css_selector="$.ok",
            request_headers={"Authorization": "Bearer secret"},
        )

    # security_scan + POST rejected at schema layer
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Scan POST",
            url="https://example.com",
            mode="security_scan",
            http_method="POST",
            request_body="{}",
        )

    # Empty keyword_must_include (", ,") rejected at schema AND fail-closed in conditional
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Empty kw list",
            url="https://example.com",
            mode="page_content",
            alert_config={"keyword_must_include": ", ,"},
        )
    from app.services import conditional

    ok, reason = conditional.should_alert(
        SimpleNamespace(mode="page_content", alert_config={"keyword_must_include": ", ,"}),
        "old",
        "new text",
    )
    assert ok is False
    assert "keyword_must_include" in (reason or "")

    # Direct fetcher refuses sending credential headers over plain http://
    monkeypatch.setattr(fetcher, "validate_url_for_fetch", lambda u, **_kw: SimpleNamespace(url=u))
    with pytest.raises(FetchError) as exc:
        fetcher.fetch_url(
            "http://api.example/private",
            timeout_seconds=10,
            max_response_bytes=10_000,
            request_headers={"Cookie": "session=abc"},
        )
    assert exc.value.code == "insecure_transport"


def test_fetcher_merges_custom_headers_case_insensitively(monkeypatch) -> None:
    seen_headers: list[dict[str, str]] = []

    @contextmanager
    def _fake_stream(url, *, timeout, headers, method="GET", content=None):
        seen_headers.append(dict(headers))
        yield SimpleNamespace(
            is_redirect=False,
            status_code=200,
            headers={"content-type": "application/json"},
            encoding="utf-8",
            iter_bytes=lambda: iter([b'{"ok":true}']),
        )

    monkeypatch.setattr(fetcher, "_pinned_stream", _fake_stream)
    monkeypatch.setattr(fetcher, "validate_url_for_fetch", lambda u, **_kw: SimpleNamespace(url=u))
    fetcher.fetch_url(
        "https://api.example/v1",
        timeout_seconds=10,
        max_response_bytes=10_000,
        mode="json_field",
        request_headers={"accept": "application/vnd.custom+json", "user-agent": "CustomBot/1"},
    )
    hdrs = seen_headers[0]
    assert hdrs.get("accept") == "application/vnd.custom+json"
    assert "Accept" not in hdrs
    assert hdrs.get("user-agent") == "CustomBot/1"
    assert "User-Agent" not in hdrs


def test_resolve_json_path_distinguishes_dot_star_key_from_bracket_wildcard() -> None:
    from app.services import structured

    assert structured.resolve_json_path({"metrics": {"*": 7}}, "$.metrics.*") == 7
    assert structured.resolve_json_path({"items": [{"v": 1}, {"v": 2}]}, "$.items[*].v") == [
        1,
        2,
    ]


def test_scoped_page_content_skips_context_dev_provider_fallback(monkeypatch) -> None:
    monkeypatch.setattr(checks.context_dev, "is_configured", lambda: True)
    monkeypatch.setattr(
        checks.context_dev,
        "scrape_markdown",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("provider fallback must not run")),
    )
    mon = _base_monitor(mode="page_content", url="https://example.com/", css_selector="#pricing")
    monkeypatch.setattr(
        checks,
        "fetch_url",
        lambda *_a, **_kw: FetchResult(
            final_url=mon.url,
            status_code=403,
            content=b"blocked",
            text="blocked",
            content_type="text/html",
            latency_ms=5,
        ),
    )
    captured: dict[str, FetchResult] = {}

    def _fake_exec(_rid, fn, **_kw):
        captured["res"] = fn(mon, SimpleNamespace())

    monkeypatch.setattr(checks, "execute_monitored_run", _fake_exec)
    checks.run_http_check.fn("run-scoped-1")
    assert captured["res"].status_code == 403


def test_csv_roundtrip_preserves_request_body_starting_with_minus(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    mon = _base_monitor(
        workspace_id=ws_id,
        mode="json_field",
        css_selector="$.ok",
        http_method="POST",
        request_body="-1",
    )
    fake_db = SimpleNamespace(
        scalars=lambda _s: SimpleNamespace(all=lambda: [mon]),
        add=lambda _o: None,
        flush=lambda: None,
        commit=lambda: None,
    )
    resp = enterprise.export_monitors(
        ws_id,
        fake_db,
        SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com"),
        SimpleNamespace(id=ws_id),
        format="csv",
    )
    csv_text = resp.body.decode("utf-8")
    assert "'-1" not in csv_text
    rows = bulk_import.parse_csv(csv_text)
    assert rows[0]["request_body"] == "-1"


def test_update_monitor_bumps_config_version_only_when_track_stock_changes(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    mon = _base_monitor(
        workspace_id=ws_id,
        mode="product_price",
        css_selector=None,
        alert_config={"price_below": 50},
        config_version=1,
    )
    monkeypatch.setattr(monitors_router, "_get_monitor", lambda *_a, **_kw: mon)
    monkeypatch.setattr(monitors_router, "write_audit", lambda *_a, **_kw: None)

    class _FakeDb:
        def add(self, _o):
            return None

        def commit(self):
            return None

        def refresh(self, _o):
            return None

        def rollback(self):
            return None

    ws = SimpleNamespace(id=ws_id)
    principal = SimpleNamespace(user_id=uuid.uuid4(), email="u@example.com")

    # Threshold-only change keeps config_version unchanged
    monitors_router.update_monitor(
        workspace_id=ws_id,
        monitor_id=mon.id,
        body=MonitorUpdate(alert_config={"price_below": 40}),
        db=_FakeDb(),
        principal=principal,
        workspace=ws,
    )
    assert mon.config_version == 1

    # Enabling track_stock changes extracted snapshot format -> bumps config_version
    monitors_router.update_monitor(
        workspace_id=ws_id,
        monitor_id=mon.id,
        body=MonitorUpdate(alert_config={"price_below": 40, "track_stock": True}),
        db=_FakeDb(),
        principal=principal,
        workspace=ws,
    )
    assert mon.config_version == 2
