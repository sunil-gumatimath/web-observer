"""Regression tests for visual, browser failover, pipeline, notification, retention, and run_guard fixes."""

from __future__ import annotations

import io
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import (
    ChangeEvent,
    Monitor,
    MonitorRun,
    NotificationChannel,
    NotificationOutbox,
    Snapshot,
    Workspace,
)
from app.models.entities import OutboxStatus, RunStatus
from app.services import (
    browser_fetch,
    context_dev,
    pipeline,
    playwright_job,
    retention,
    storage,
    visual,
)
from app.services.fetcher import FetchError, FetchResult
from app.workers import browser_checks, checks, notifications, run_guard


def _tiny_png() -> bytes:
    img = Image.new("RGB", (32, 32), color=(12, 34, 56))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _sqlite_factory(db_path: str | None = None):
    if db_path is not None:
        engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
    else:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


# ---------------------------------------------------------------------------
# 1. Visual mode HTTP status, headers, and bot challenge propagation
# ---------------------------------------------------------------------------


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    html: str = "<html><body><h1>Hello</h1></body></html>",
    png: bytes | None = None,
    route_urls: list[tuple[str, str, str]] | None = None,
):
    shot_bytes = png or _tiny_png()
    captured_routes: list[dict[str, object]] = []

    class _FakeLocator:
        @property
        def first(self):
            return self

        def wait_for(self, timeout=None):
            return None

        def screenshot(self, **kwargs):
            return shot_bytes

    class _FakePage:
        def __init__(self):
            self._handler = None
            self.url = "https://example.com/"

        def add_init_script(self, script):
            return None

        def route(self, pattern, handler):
            self._handler = handler

        def on(self, event, handler):
            return None

        def goto(self, url, wait_until=None, timeout=None):
            self.url = url
            if route_urls and self._handler is not None:
                for req_url, rtype, method in route_urls:
                    outcome: dict[str, object] = {}

                    class _Route:
                        def __init__(self_r, sink: dict[str, object]):
                            self_r._sink = sink

                        def continue_(self_r):
                            self_r._sink["action"] = "continue"

                        def abort(self_r):
                            self_r._sink["action"] = "abort"

                        def fulfill(self_r, **kw):
                            self_r._sink["action"] = "fulfill"
                            self_r._sink.update(kw)

                    req = SimpleNamespace(url=req_url, resource_type=rtype, method=method)
                    self._handler(_Route(outcome), req)
                    captured_routes.append({"url": req_url, **outcome})
            return SimpleNamespace(status=status, headers=headers or {})

        def wait_for_load_state(self, state, timeout=None):
            return None

        def wait_for_timeout(self, ms):
            return None

        def content(self):
            return html

        def locator(self, selector):
            return _FakeLocator()

        def evaluate(self, expr):
            return 720

        def screenshot(self, **kwargs):
            return shot_bytes

    class _FakeContext:
        def __init__(self):
            self._page = _FakePage()

        def new_page(self):
            return self._page

        def route(self, pattern, handler):
            self._page.route(pattern, handler)

        def route_web_socket(self, pattern, handler):
            return None

        def on(self, event, handler):
            return None

        def close(self):
            return None

    class _FakeBrowser:
        def new_context(self, **kwargs):
            return _FakeContext()

        def close(self):
            return None

    class _FakePlaywright:
        def __init__(self):
            self.chromium = SimpleNamespace(launch=lambda **kw: _FakeBrowser())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_sync = SimpleNamespace(
        TimeoutError=TimeoutError,
        sync_playwright=lambda: _FakePlaywright(),
    )
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync)
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_sync))
    return captured_routes


def test_visual_capture_preserves_http_status_and_pipeline_fails_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        visual,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    _install_fake_playwright(
        monkeypatch, status=503, html="<html><body>Service Unavailable</body></html>"
    )

    cap = visual._capture_screenshot_inline("https://example.com/")
    assert cap.status_code == 503

    res = visual.visual_to_fetch_result(cap, url="https://example.com/")
    assert res.status_code == 503

    engine, factory = _sqlite_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Vis WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Vis",
                url="https://example.com/",
                mode="visual",
                js_required=True,
                screenshots_enabled=True,
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()
            run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"vis:{uuid.uuid4()}",
                scheduled_at=datetime.now(UTC),
                started_at=datetime.now(UTC),
                status=RunStatus.RUNNING.value,
                attempt=1,
            )
            db.add(run)
            db.commit()

            out = pipeline.apply_fetch_result(db, monitor=mon, run=run, result=res, store_raw=False)
            assert out.status == RunStatus.FAILED.value
            assert out.error_code == "http_server_error"
            assert run.status == RunStatus.FAILED.value
            assert run.http_status == 503
    finally:
        engine.dispose()


def test_visual_capture_detects_header_only_bot_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        visual,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    _install_fake_playwright(
        monkeypatch,
        status=403,
        headers={"cf-mitigated": "challenge"},
        html="<html><body>Access denied</body></html>",
    )

    with pytest.raises(FetchError) as exc:
        visual._capture_screenshot_inline("https://example.com/")
    assert exc.value.code == "bot_challenge"
    assert exc.value.http_status == 403


def test_playwright_job_preserves_http_status_for_screenshot_and_fetch(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import os

    monkeypatch.setattr(os, "environ", os.environ.copy())
    os.environ.pop("WEB_OBSERVER_PLAYWRIGHT_CHILD", None)
    # 1. Successful screenshot writes status_code into meta.json
    png = _tiny_png()
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *a, **k: visual.VisualCapture(
            png_bytes=png, ahash="00", sha256="11", width=32, height=32, status_code=404
        ),
    )
    out_png = tmp_path / "shot.png"
    meta_json = tmp_path / "meta.json"
    rc = playwright_job.main(
        [
            "screenshot",
            "--url",
            "https://example.com",
            "--out",
            str(out_png),
            "--meta",
            str(meta_json),
        ]
    )
    assert rc == 0
    assert json.loads(meta_json.read_text(encoding="utf-8"))["status_code"] == 404

    # 2. Failed fetch surfaces http_status in stderr JSON
    monkeypatch.setattr(
        browser_fetch,
        "fetch_url_browser",
        lambda *a, **k: (_ for _ in ()).throw(
            FetchError("bot_challenge", "blocked", http_status=403)
        ),
    )
    rc_err = playwright_job.main(
        [
            "fetch",
            "--url",
            "https://example.com",
            "--out",
            str(tmp_path / "b"),
            "--meta",
            str(tmp_path / "m"),
        ]
    )
    assert rc_err == 1
    err_json = json.loads(capsys.readouterr().err.strip())
    assert err_json["error_code"] == "bot_challenge"
    assert err_json["http_status"] == 403


def test_visual_worker_skips_screenshot_save_on_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[str] = []
    monkeypatch.setattr(storage, "put_bytes", lambda **kw: stored.append(kw["key"]))
    monkeypatch.setattr(
        "app.services.visual.capture_with_provider_fallback",
        lambda *a, **k: visual.VisualCapture(
            png_bytes=_tiny_png(), ahash="aa", sha256="bb", width=32, height=32, status_code=500
        ),
    )
    monkeypatch.setattr(
        browser_checks,
        "_redis",
        lambda: SimpleNamespace(eval=lambda *a: 1, expire=lambda *a: True),
    )

    captured_result: list[FetchResult] = []
    mon = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        url="https://example.com",
        mode="visual",
        css_selector=None,
        timeout_seconds=30,
        max_response_bytes=1_000_000,
    )

    def fake_execute(run_id, fetch_fn, *, pre_run_hook=None, worker_label=""):
        captured_result.append(fetch_fn(mon, SimpleNamespace()))

    monkeypatch.setattr(browser_checks, "execute_monitored_run", fake_execute)
    browser_checks.run_browser_check.fn(str(uuid.uuid4()))

    assert stored == []
    assert captured_result[0].status_code == 500


# ---------------------------------------------------------------------------
# 2. CDN / third-party public assets & SSRF safety
# ---------------------------------------------------------------------------


def test_visual_public_assets_fetches_cdn_and_blocks_private_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_validate(url: str, resolve_dns: bool = True):
        if "169.254.169.254" in url:
            from app.security.ssrf import SSRFError

            raise SSRFError("blocked_address", "metadata blocked")
        return SimpleNamespace(url=url, hostname="example.com", resolved_ips=["93.184.216.34"])

    monkeypatch.setattr(visual, "validate_url_for_fetch", fake_validate)

    from app.services import fetcher

    fetched_cdn: list[str] = []

    def fake_fetch_binary(url: str, *, timeout_seconds: int, max_response_bytes: int, **kwargs):
        if "169.254.169.254" in url:
            raise FetchError("blocked_address", "metadata blocked")
        fetched_cdn.append(url)
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b"body{color:red}",
            text="",
            content_type="text/css",
            latency_ms=5,
        )

    monkeypatch.setattr(fetcher, "fetch_binary", fake_fetch_binary)
    routes = _install_fake_playwright(
        monkeypatch,
        route_urls=[
            ("https://cdn.example.net/app.css", "stylesheet", "GET"),
            ("http://169.254.169.254/latest.png", "image", "GET"),
        ],
    )

    visual._capture_screenshot_inline("https://example.com/", allow_public_assets=True)
    assert fetched_cdn == ["https://cdn.example.net/app.css"]
    assert routes[0]["action"] == "fulfill"
    assert routes[0]["status"] == 200
    assert routes[1]["action"] == "abort"


def test_visual_public_asset_blocks_non_standard_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        visual,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url,
            hostname="example.com",
            resolved_ips=["93.184.216.34"],
        ),
    )

    from app.services import fetcher

    fetched_cdn: list[str] = []

    def fake_fetch_binary(url: str, *, timeout_seconds: int, max_response_bytes: int, **kwargs):
        fetched_cdn.append(url)
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b"body",
            text="",
            content_type="text/css",
            latency_ms=5,
        )

    monkeypatch.setattr(fetcher, "fetch_binary", fake_fetch_binary)
    routes = _install_fake_playwright(
        monkeypatch,
        route_urls=[("https://cdn.example.net:8443/app.css", "stylesheet", "GET")],
    )

    visual._capture_screenshot_inline("https://example.com/", allow_public_assets=True)

    assert fetched_cdn == []
    assert routes[0]["action"] == "abort"


def _visual_redirect_setup(monkeypatch, *, page_url, hop_url, final_url):
    """Fake fetch_binary honouring the redirect_validator contract."""
    monkeypatch.setattr(
        visual,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    from app.services import fetcher

    seen_hops: list[str] = []

    def fake_fetch_binary(url, *, timeout_seconds, max_response_bytes, redirect_validator=None):
        # Simulate a CDN redirect chain: the validator must be consulted
        # on the hop before it is requested.
        seen_hops.append(hop_url)
        if redirect_validator is not None and not redirect_validator(hop_url):
            raise FetchError("redirect_blocked", f"Redirect target blocked: {hop_url}")
        return FetchResult(
            final_url=final_url,
            status_code=200,
            content=b"body{color:red}",
            text="",
            content_type="text/css",
            latency_ms=5,
        )

    monkeypatch.setattr(fetcher, "fetch_binary", fake_fetch_binary)
    routes = _install_fake_playwright(
        monkeypatch,
        route_urls=[("https://cdn.example.net/app.css", "stylesheet", "GET")],
    )
    visual._capture_screenshot_inline(page_url, allow_public_assets=True)
    return routes, seen_hops


def test_visual_public_asset_redirect_hop_to_non_standard_port_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 443 -> :8443 cross-origin redirect must not bypass the port policy,
    # even though the initial CDN request itself is on a standard port.
    routes, seen_hops = _visual_redirect_setup(
        monkeypatch,
        page_url="https://example.com/",
        hop_url="https://cdn.example.net:8443/app.css",
        final_url="https://cdn.example.net:8443/app.css",
    )
    assert seen_hops == ["https://cdn.example.net:8443/app.css"]
    assert routes[0]["action"] == "abort"


def test_visual_public_asset_redirect_back_to_monitored_origin_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Page on :8443, CDN stylesheet redirects back to the monitored origin:
    # same-origin assets on a non-standard port already pass directly, so
    # the redirect hop back to that origin must pass too.
    routes, seen_hops = _visual_redirect_setup(
        monkeypatch,
        page_url="https://example.com:8443/",
        hop_url="https://example.com:8443/app.css",
        final_url="https://example.com:8443/app.css",
    )
    assert seen_hops == ["https://example.com:8443/app.css"]
    assert routes[0]["action"] == "fulfill"


def test_browser_checks_enable_public_assets_for_visual_and_alert_screenshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_flags: list[bool | None] = []
    monkeypatch.setattr(
        "app.services.visual.capture_with_provider_fallback",
        lambda *a, **kw: (
            seen_flags.append(kw.get("allow_public_assets"))
            or visual.VisualCapture(
                png_bytes=_tiny_png(), ahash="0", sha256="0", width=32, height=32
            )
        ),
    )
    monkeypatch.setattr(storage, "put_bytes", lambda **kw: kw["key"])
    monkeypatch.setattr(
        browser_checks,
        "_redis",
        lambda: SimpleNamespace(eval=lambda *a: 1, expire=lambda *a: True),
    )
    mon = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        url="https://example.com",
        mode="visual",
        css_selector=None,
        timeout_seconds=30,
        max_response_bytes=1_000_000,
    )
    monkeypatch.setattr(
        browser_checks,
        "execute_monitored_run",
        lambda run_id, fetch_fn, **kw: fetch_fn(mon, SimpleNamespace()),
    )
    browser_checks.run_browser_check.fn(str(uuid.uuid4()))

    change_id = uuid.uuid4()
    run_id = uuid.uuid4()
    change = SimpleNamespace(id=change_id, monitor_id=mon.id, run_id=run_id)
    mon_page = SimpleNamespace(
        id=mon.id,
        mode="page_content",
        url="https://example.com",
        css_selector=None,
        screenshots_enabled=True,
    )

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, model, pk):
            return change if model.__name__ == "ChangeEvent" else mon_page

        def scalars(self, stmt):
            return SimpleNamespace(all=lambda: [])

        def commit(self):
            return None

    monkeypatch.setattr(browser_checks, "SessionLocal", lambda: _DB())
    monkeypatch.setattr(storage, "object_exists", lambda _k: False)
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *a, **kw: (
            seen_flags.append(kw.get("allow_public_assets"))
            or visual.VisualCapture(
                png_bytes=_tiny_png(), ahash="0", sha256="0", width=32, height=32
            )
        ),
    )
    browser_checks.capture_alert_screenshot.fn(str(change_id))

    assert seen_flags == [True, True]


# ---------------------------------------------------------------------------
# 4. Pipeline fixes: json_field empty string, base_url fallback, product_price
# ---------------------------------------------------------------------------


def test_json_field_empty_string_is_valid_snapshot_and_diff(tmp_path) -> None:
    engine, factory = _sqlite_factory(str(tmp_path / "json_field.db"))
    try:
        with factory() as db:
            ws = Workspace(name="JSON WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Status msg",
                url="https://api.example.com/status",
                mode="json_field",
                css_selector="$.message",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()

            run1 = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"r1:{uuid.uuid4()}",
                scheduled_at=datetime.now(UTC),
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
                status=RunStatus.RUNNING.value,
                attempt=1,
            )
            db.add(run1)
            db.commit()

            res1 = pipeline.apply_fetch_result(
                db,
                monitor=mon,
                run=run1,
                result=FetchResult(
                    final_url=mon.url,
                    status_code=200,
                    content=b'{"message": ""}',
                    text='{"message": ""}',
                    content_type="application/json",
                    latency_ms=5,
                ),
                store_raw=False,
            )
            assert res1.status == RunStatus.SUCCEEDED.value
            assert res1.is_baseline is True

            run2 = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"r2:{uuid.uuid4()}",
                scheduled_at=datetime.now(UTC),
                started_at=datetime.now(UTC),
                status=RunStatus.RUNNING.value,
                attempt=1,
            )
            db.add(run2)
            db.commit()

            res2 = pipeline.apply_fetch_result(
                db,
                monitor=mon,
                run=run2,
                result=FetchResult(
                    final_url=mon.url,
                    status_code=200,
                    content=b'{"message": "degraded"}',
                    text='{"message": "degraded"}',
                    content_type="application/json",
                    latency_ms=5,
                ),
                store_raw=False,
            )
            assert res2.status == RunStatus.SUCCEEDED.value
            assert res2.change_event_id is not None
            ce = db.get(ChangeEvent, res2.change_event_id)
            assert ce is not None
            assert ce.diff_summary == "Value changed: (empty) -> degraded"
    finally:
        engine.dispose()


def test_extract_main_markdown_falls_back_to_monitor_url_when_final_url_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_base: list[str | None] = []
    monkeypatch.setattr(
        pipeline,
        "extract_main_markdown",
        lambda html, *, base_url=None, **kw: seen_base.append(base_url) or "main content",
    )
    mon = SimpleNamespace(
        id=uuid.uuid4(),
        url="https://example.com/page",
        mode="page_content",
        css_selector=None,
        ignore_selectors=[],
        ignore_regexes=[],
    )
    res = FetchResult(
        final_url="",
        status_code=200,
        content=b"<html><body><p>Hello</p></body></html>",
        text="<html><body><p>Hello</p></body></html>",
        content_type="text/html",
        latency_ms=5,
    )
    text, _ = pipeline.extract_normalized(mon, res)
    assert text == "main content"
    assert seen_base == ["https://example.com/page"]


def test_unscoped_product_price_skips_page_fetch_and_double_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context_dev, "is_configured", lambda: True)
    monkeypatch.setattr(
        "app.security.ssrf.validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(url=url),
    )
    provider_calls = 0

    def fake_price(url, *, timeout_seconds=30):
        nonlocal provider_calls
        provider_calls += 1
        return "USD 29.99"

    monkeypatch.setattr(context_dev, "scrape_product_price", fake_price)
    mon = SimpleNamespace(
        id=uuid.uuid4(),
        url="https://shop.example.com/item",
        mode="product_price",
        css_selector=None,
        ignore_selectors=[],
        ignore_regexes=[],
        timeout_seconds=30,
    )
    fetched = checks.fetch_product_price_with_provider(
        mon,
        fallback_fetch=lambda: (_ for _ in ()).throw(AssertionError("page fetch must be skipped")),
    )
    assert provider_calls == 1
    normalized, _ = pipeline.extract_normalized(mon, fetched)
    assert normalized == "USD 29.99"
    assert provider_calls == 1


# ---------------------------------------------------------------------------
# 5. Duplicate alert screenshot reuse, notification screenshot_path, retention, run_guard
# ---------------------------------------------------------------------------


def test_capture_alert_screenshot_reuses_existing_run_screenshot_for_non_visual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mon_id = uuid.uuid4()
    run_id = uuid.uuid4()
    change_id = uuid.uuid4()
    change = SimpleNamespace(id=change_id, monitor_id=mon_id, run_id=run_id)
    mon = SimpleNamespace(
        id=mon_id, mode="page_content", url="https://example.com", css_selector=None
    )
    outbox = SimpleNamespace(payload={"kind": "change"}, status=OutboxStatus.PENDING.value)

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, model, pk):
            return change if model.__name__ == "ChangeEvent" else mon

        def scalars(self, stmt):
            return SimpleNamespace(all=lambda: [outbox])

        def commit(self):
            return None

    monkeypatch.setattr(browser_checks, "SessionLocal", lambda: _DB())
    monkeypatch.setattr(
        storage, "object_exists", lambda key: key == f"screenshots/{mon_id}/{run_id}.png"
    )
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reuse existing screenshot")),
    )
    monkeypatch.setattr("sqlalchemy.orm.attributes.flag_modified", lambda *a: None)

    browser_checks.capture_alert_screenshot.fn(str(change_id))
    assert outbox.payload["screenshot_path"] == f"screenshots/{mon_id}/{run_id}.png"


def test_deliver_outbox_message_includes_screenshot_ref_and_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, factory = _sqlite_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Notif WS", plan="free")
            db.add(ws)
            db.flush()
            ch = NotificationChannel(
                workspace_id=ws.id,
                type="slack",
                address="https://hooks.slack.com/services/T00/B00/ZZZ",
                enabled=True,
            )
            db.add(ch)
            db.flush()
            outbox = NotificationOutbox(
                workspace_id=ws.id,
                channel_id=ch.id,
                payload={
                    "kind": "change",
                    "monitor_name": "Pricing",
                    "url": "https://example.com/pricing",
                    "summary": "Price changed",
                    "screenshot_path": "screenshots/mon/run.png",
                    "change_event_id": str(uuid.uuid4()),
                    "channel_type": "slack",
                    "_quota_reserved": True,
                },
                status=OutboxStatus.PENDING.value,
                idempotency_key=f"n:{uuid.uuid4()}",
            )
            db.add(outbox)
            db.commit()
            oid = outbox.id

        monkeypatch.setattr(notifications, "SessionLocal", factory)
        monkeypatch.setattr(storage, "object_exists", lambda key: True)
        monkeypatch.setattr(
            storage,
            "presigned_get_url",
            lambda key, expires_in=3600: f"https://cdn.example.com/{key}",
        )
        slack_posts: list[dict] = []

        def fake_pinned_post(url, payload, **kw):
            slack_posts.append(payload)
            return SimpleNamespace(raise_for_status=lambda: None)

        monkeypatch.setattr(notifications, "_pinned_post", fake_pinned_post)

        notifications.deliver_outbox_message(str(oid))
        assert len(slack_posts) == 1
        blocks = slack_posts[0]["blocks"]
        assert any(
            b.get("type") == "image"
            and b.get("image_url") == "https://cdn.example.com/screenshots/mon/run.png"
            for b in blocks
        )
        assert "https://cdn.example.com/screenshots/mon/run.png" in blocks[1]["text"]["text"]
    finally:
        engine.dispose()


def test_retention_deletes_run_screenshot_when_monitor_run_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, factory = _sqlite_factory()
    deleted_keys: list[str] = []
    try:
        monkeypatch.setattr(
            retention,
            "get_settings",
            lambda: SimpleNamespace(
                snapshot_retention_days=30,
                snapshot_object_retention_days=120,
                run_retention_days=90,
                change_event_retention_days=365,
            ),
        )
        monkeypatch.setattr(retention, "object_exists", lambda key: key.startswith("screenshots/"))
        monkeypatch.setattr(
            retention, "delete_object", lambda key: deleted_keys.append(key) or True
        )

        now = datetime.now(UTC)
        with factory() as db:
            ws = Workspace(name="Ret WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Vis",
                url="https://example.com/",
                mode="visual",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=now,
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()
            old_run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"ret:{uuid.uuid4()}",
                scheduled_at=now - timedelta(days=100),
                created_at=now - timedelta(days=100),
                status=RunStatus.SUCCEEDED.value,
                attempt=1,
            )
            newer_run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"ret-new:{uuid.uuid4()}",
                scheduled_at=now - timedelta(days=5),
                created_at=now - timedelta(days=5),
                status=RunStatus.SUCCEEDED.value,
                attempt=1,
            )
            db.add_all([old_run, newer_run])
            db.flush()
            # Snapshot is 100d old (< 120d object_cutoff) and pinned by a ChangeEvent:
            # deleting old_run nulls Snapshot.run_id, so retention must remove the
            # screenshot key before deleting old_run.
            snap = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                run_id=old_run.id,
                content_hash="h1",
                normalized_text="ahash:00",
                created_at=now - timedelta(days=100),
            )
            db.add(snap)
            db.flush()
            ce = ChangeEvent(
                workspace_id=ws.id,
                monitor_id=mon.id,
                run_id=old_run.id,
                new_snapshot_id=snap.id,
                new_hash="h1",
                created_at=now - timedelta(days=100),
            )
            db.add(ce)
            db.commit()

            expected_key = f"screenshots/{mon.id}/{old_run.id}.png"
            res = retention.purge_expired_snapshots(db, now=now)
            assert res.runs_deleted == 1
            assert expected_key in deleted_keys
    finally:
        engine.dispose()


def test_run_guard_does_not_count_failure_when_run_already_committed_succeeded(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, factory = _sqlite_factory(str(tmp_path / "run_guard.db"))
    try:
        with factory() as db:
            ws = Workspace(name="Guard WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Site",
                url="https://example.com/",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
                consecutive_failures=0,
            )
            db.add(mon)
            db.flush()
            run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"g:{uuid.uuid4()}",
                scheduled_at=datetime.now(UTC),
                queued_at=datetime.now(UTC),
                status=RunStatus.QUEUED.value,
                attempt=1,
            )
            db.add(run)
            db.commit()
            run_id = run.id
            mon_id = mon.id

        @contextmanager
        def _session_ctx():
            with factory() as s:
                yield s

        monkeypatch.setattr(run_guard, "SessionLocal", _session_ctx)
        monkeypatch.setattr(run_guard, "assert_domain_allowed", lambda u: "example.com")
        monkeypatch.setattr(run_guard, "acquire_domain_slot", lambda d: None)
        monkeypatch.setattr(run_guard, "release_domain_slot", lambda d: None)
        monkeypatch.setattr(run_guard, "record_domain_success", lambda d: None)
        domain_failures: list[str] = []
        monkeypatch.setattr(run_guard, "record_domain_failure", domain_failures.append)
        monkeypatch.setattr("app.services.pipeline.put_bytes", lambda **kw: kw["key"])

        def boom_outcome(db, *, monitor, succeeded, **kw):
            if succeeded:
                raise RuntimeError("transient notification outcome failure")
            raise AssertionError("must not call failure accounting for SUCCEEDED run")

        monkeypatch.setattr(run_guard, "record_run_outcome", boom_outcome)

        html = b"<html><body><p>Valid page content here</p></body></html>"
        run_guard.execute_monitored_run(
            str(run_id),
            lambda m, d: FetchResult(
                final_url="https://example.com/",
                status_code=200,
                content=html,
                text=html.decode(),
                content_type="text/html",
                latency_ms=5,
            ),
        )

        with factory() as db:
            saved_run = db.get(MonitorRun, run_id)
            saved_mon = db.get(Monitor, mon_id)
            assert saved_run is not None and saved_run.status == RunStatus.SUCCEEDED.value
            assert saved_mon is not None and saved_mon.consecutive_failures == 0
            assert domain_failures == []
    finally:
        engine.dispose()


def test_run_guard_handles_pending_rollback_flush_error_cleanly(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DB flush error inside apply_fetch_result puts `db` in PendingRollbackError
    and leaves `run` expired. The except handler must still run fail_run() cleanly."""
    from sqlalchemy.exc import IntegrityError

    engine, factory = _sqlite_factory(str(tmp_path / "pending_rollback.db"))
    try:
        with factory() as db:
            ws = Workspace(name="Flush Err WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Site",
                url="https://example.com/",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
                consecutive_failures=0,
            )
            db.add(mon)
            db.flush()
            run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"pr:{uuid.uuid4()}",
                scheduled_at=datetime.now(UTC),
                queued_at=datetime.now(UTC),
                status=RunStatus.QUEUED.value,
                attempt=1,
            )
            db.add(run)
            db.commit()
            run_id = run.id
            mon_id = mon.id

        @contextmanager
        def _session_ctx():
            with factory() as s:
                yield s

        monkeypatch.setattr(run_guard, "SessionLocal", _session_ctx)
        monkeypatch.setattr(run_guard, "assert_domain_allowed", lambda u: "example.com")
        monkeypatch.setattr(run_guard, "acquire_domain_slot", lambda d: None)
        monkeypatch.setattr(run_guard, "release_domain_slot", lambda d: None)
        domain_failures: list[str] = []
        monkeypatch.setattr(run_guard, "record_domain_failure", domain_failures.append)
        monkeypatch.setattr(run_guard, "enqueue_outbox", lambda ids: None)

        def fail_on_flush(db, *, monitor, run, result, store_raw=True):
            # Trigger a real flush IntegrityError so `db` enters PendingRollbackError
            # while `run` is expired from the earlier claim commit.
            db.add(
                MonitorRun(
                    monitor_id=monitor.id,
                    workspace_id=monitor.workspace_id,
                    config_version=1,
                    idempotency_key=f"dup:{run.id}",
                    scheduled_at=datetime.now(UTC),
                    status=RunStatus.QUEUED.value,
                    attempt=1,
                )
            )
            db.add(
                MonitorRun(
                    monitor_id=monitor.id,
                    workspace_id=monitor.workspace_id,
                    config_version=1,
                    idempotency_key=f"dup:{run.id}",
                    scheduled_at=datetime.now(UTC),
                    status=RunStatus.QUEUED.value,
                    attempt=1,
                )
            )
            db.flush()
            raise AssertionError("unreachable")

        monkeypatch.setattr(run_guard, "apply_fetch_result", fail_on_flush)

        html = b"<html><body><p>Valid page content here</p></body></html>"
        try:
            run_guard.execute_monitored_run(
                str(run_id),
                lambda m, d: FetchResult(
                    final_url="https://example.com/",
                    status_code=200,
                    content=html,
                    text=html.decode(),
                    content_type="text/html",
                    latency_ms=5,
                ),
            )
        except IntegrityError as exc:
            raise AssertionError("PendingRollbackError / IntegrityError leaked") from exc

        with factory() as db:
            saved_run = db.get(MonitorRun, run_id)
            saved_mon = db.get(Monitor, mon_id)
            assert saved_run is not None
            assert saved_run.status == RunStatus.FAILED.value
            assert saved_run.error_code == "internal_error"
            assert saved_mon is not None
            assert saved_mon.consecutive_failures == 1
            assert domain_failures == ["example.com"]
    finally:
        engine.dispose()
