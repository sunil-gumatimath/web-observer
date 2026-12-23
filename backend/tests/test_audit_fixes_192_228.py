"""Regression tests for audit issues #192-#228."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.scheduler import _MAX_INTERVAL_MINUTES, _claim_slot, _next_run_for_slot
from app.schemas import MonitorCreate, MonitorUpdate
from app.services import branding, html_meta, rss, sitemap
from app.services.branding import BrandMeta, is_brand_preview_asset_key, store_brand_assets
from app.services.extract import ExtractionError, extract_markdown
from app.services.run_logs import build_run_log_filters
from app.workers.notifications import _safe_log_target, _send_discord


def test_schedule_interval_minutes_bounded_and_clamped():
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Too big",
            url="https://example.com",
            schedule_interval_minutes=10**15,
        )
    with pytest.raises(ValidationError):
        MonitorUpdate(schedule_interval_minutes=10**15)

    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    slot = _claim_slot(now, 10**15)
    nxt = _next_run_for_slot(now, 10**15)
    assert slot <= now < nxt
    assert (nxt - slot).total_seconds() <= _MAX_INTERVAL_MINUTES * 60


def test_extract_markdown_deep_nesting_raises_extraction_error():
    deep_html = "<html><body>" + "<div>" * 1000 + "hello world" + "</div>" * 1000 + "</body></html>"
    with pytest.raises(ExtractionError):
        extract_markdown(deep_html)


def test_malformed_urls_do_not_raise_value_error():
    rss.extract_rss_items(
        "<rss><channel><item><title>x</title><link>http://[</link></item></channel></rss>"
    )
    branding._abs("https://example.com/", "http://[")
    assert (
        sitemap._same_origin("https://example.com:99999/sitemap.xml", "https://example.com/")
        is False
    )
    html_meta.extract_html_meta_items(
        '<html><head><meta property="og:image" content="http://["></head></html>',
        "https://example.com/",
    )


def test_sitemap_partial_child_failure_raises(monkeypatch):
    def fake_fetch(url: str, *, timeout_seconds: float, max_bytes: int):
        if url.endswith("/sitemap.xml"):
            return (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<sitemap><loc>https://example.com/good.xml</loc></sitemap>"
                "<sitemap><loc>https://example.com/broken.xml</loc></sitemap>"
                "</sitemapindex>"
            )
        if url.endswith("/good.xml"):
            return (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<url><loc>https://example.com/a</loc></url>"
                "</urlset>"
            )
        raise sitemap.SitemapError("http_error", "HTTP 500")

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)
    with pytest.raises(sitemap.SitemapError) as exc_info:
        sitemap.discover_sitemap_urls("https://example.com/", timeout_seconds=5)
    assert exc_info.value.code == "sitemap_partial"


def test_build_run_log_filters_handles_max_date():
    conds = build_run_log_filters(uuid.uuid4(), date_to="9999-12-31")
    assert isinstance(conds, list)


def test_is_brand_preview_asset_key():
    mid = uuid.uuid4()
    assert is_brand_preview_asset_key(f"brand-assets/{mid}/preview.png") is True
    assert is_brand_preview_asset_key(f"brand-assets/{mid}/logo.png") is False
    assert is_brand_preview_asset_key(f"brand-assets/{mid}/hero.png") is False


def test_store_brand_assets_preserves_hero_on_download_failure(monkeypatch):
    class FakeMonitor:
        id = uuid.uuid4()
        brand = {
            "hero_path": "brand-assets/old/hero.png",
            "hero_url": "https://example.com/old-hero.png",
        }

    deleted: list[str] = []
    monkeypatch.setattr(branding, "_download_image", lambda _url: None)
    monkeypatch.setattr("app.services.storage.delete_object", lambda k: deleted.append(k))
    result = store_brand_assets(
        FakeMonitor(),
        BrandMeta(title="New", hero_candidates=["https://example.com/new-hero.png"]),
    )
    assert result["hero_path"] == "brand-assets/old/hero.png"
    assert result["hero_url"] == "https://example.com/old-hero.png"
    assert deleted == []


def test_discord_payload_disables_allowed_mentions(monkeypatch):
    sent: dict = {}

    class FakeResp:
        def raise_for_status(self) -> None:
            return None

    def fake_post(_url: str, payload: dict):
        sent["payload"] = payload
        return FakeResp()

    monkeypatch.setattr("app.workers.notifications._pinned_post", fake_post)
    _send_discord("https://discord.com/api/webhooks/1/2", "title", "hi @everyone")
    assert sent["payload"]["allowed_mentions"] == {"parse": []}


def test_safe_log_target_redacts_email():
    assert _safe_log_target("email", "alice@example.com") == "a***@example.com"
    assert _safe_log_target("email", "not-an-email") == "redacted"


def test_sitemap_index_children_are_capped_at_twenty(monkeypatch):
    children = [f"https://example.com/sitemap-{i}.xml" for i in range(25)]
    fetched: list[str] = []

    def fake_read(url: str, **_kwargs):
        fetched.append(url)
        if url.endswith("/sitemap.xml"):
            return ("sitemapindex", children)
        if url in children:
            return ("urlset", [f"{url}#page"])
        return None

    monkeypatch.setattr(sitemap, "_read_sitemap_document", fake_read)

    with pytest.raises(sitemap.SitemapError) as exc_info:
        sitemap.discover_sitemap_urls("https://example.com/", timeout_seconds=5)

    assert exc_info.value.code == "sitemap_partial"
    assert sum(1 for url in fetched if url in children) == sitemap._MAX_CHILD_SITEMAPS


def test_workspace_patch_rejects_explicit_nulls():
    from fastapi import HTTPException

    from app.routers import workspaces
    from app.schemas import WorkspaceUpdate

    workspace = SimpleNamespace(id=uuid.uuid4(), name="Team")

    for field in ("name", "digest_cadence", "digest_hour_utc", "ai_summaries_enabled"):
        body = WorkspaceUpdate(**{field: None})
        with pytest.raises(HTTPException) as exc_info:
            workspaces.update_workspace(
                workspace_id=workspace.id,
                body=body,
                db=None,
                principal=None,
                workspace=workspace,
            )
        assert exc_info.value.status_code == 422


def test_import_monitors_marks_slow_dns_candidates_as_errors(monkeypatch):
    """A resolver that misses the 30s deadline must not block the import.

    The clock jumps past the deadline after the first future is inspected, so
    the code takes its timeout branch and marks every remaining candidate as a
    DNS error instead of waiting on the pool.
    """
    import concurrent.futures
    import time as time_module

    from app.services import bulk_import

    class _SlowFuture:
        def result(self, timeout=None):
            raise TimeoutError("dns did not answer within the slice")

    class _FakePool:
        def __init__(self, **_kwargs) -> None:
            pass

        def submit(self, _fn, _url):
            return _SlowFuture()

        def shutdown(self, **_kwargs) -> None:
            return None

    class _FakeDB:
        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: [])

    ticks = iter([0.0, 31.0, 31.0, 31.0])
    monkeypatch.setattr(time_module, "monotonic", lambda: next(ticks, 31.0))
    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _FakePool)
    monkeypatch.setattr(concurrent.futures, "as_completed", lambda futures: iter(list(futures)))

    result = bulk_import.import_monitors(
        _FakeDB(),
        SimpleNamespace(id=uuid.uuid4(), plan="free"),
        [
            {"name": "One", "url": "https://slow-1.example.com"},
            {"name": "Two", "url": "https://slow-2.example.com"},
        ],
    )

    assert result.created == []
    assert [e["error"] for e in result.errors] == [
        "dns_error: DNS validation timed out",
        "dns_error: DNS validation timed out",
    ]
