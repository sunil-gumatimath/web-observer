from app.services import branding
from app.services.branding import fetch_brand_info, parse_brand_meta
from app.services.fetcher import FetchError


def test_parse_brand_meta_og_image():
    html = '<html><head><meta property="og:image" content="/img/cover.jpg"></head></html>'
    meta = parse_brand_meta(html, "https://example.com/item")
    assert "https://example.com/img/cover.jpg" in meta.hero_candidates


def test_parse_brand_meta_json_ld_product():
    html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org/",
          "@type": "Product",
          "name": "Wireless Earbuds",
          "image": "https://example.com/product.png"
        }
        </script>
      </head>
    </html>
    """
    meta = parse_brand_meta(html, "https://example.com/p/123")
    assert "https://example.com/product.png" in meta.hero_candidates


def test_parse_brand_meta_json_ld_array():
    html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org/",
          "@type": "Product",
          "image": ["https://example.com/p1.png", "https://example.com/p2.png"]
        }
        </script>
      </head>
    </html>
    """
    meta = parse_brand_meta(html, "https://example.com/p/123")
    assert "https://example.com/p1.png" in meta.hero_candidates
    assert "https://example.com/p2.png" in meta.hero_candidates


def test_parse_brand_meta_product_meta_tags():
    html = '<html><head><meta property="product:image" content="https://example.com/prod.jpg"></head></html>'
    meta = parse_brand_meta(html, "https://example.com")
    assert "https://example.com/prod.jpg" in meta.hero_candidates


def test_parse_brand_meta_link_image_src():
    html = '<html><head><link rel="image_src" href="https://example.com/preview.png"></head></html>'
    meta = parse_brand_meta(html, "https://example.com")
    assert "https://example.com/preview.png" in meta.hero_candidates


def test_parse_brand_meta_img_fallback():
    html = '<html><body><img id="landingImage" src="https://example.com/landing.jpg"></body></html>'
    meta = parse_brand_meta(html, "https://example.com")
    assert "https://example.com/landing.jpg" in meta.hero_candidates


def test_fetch_brand_info_uses_logo_fallbacks_when_page_fetch_fails(monkeypatch):
    """Sites that block the HTML fetch must still get a favicon/logo preview."""

    def blocked(*_args, **_kwargs):
        raise FetchError("blocked", "blocked")

    monkeypatch.setattr(branding, "fetch_url", blocked)
    meta = fetch_brand_info("https://openai.com/news/")

    assert meta.from_fallback is True
    assert "https://www.google.com/s2/favicons?domain=openai.com&sz=256" in meta.logo_candidates
    assert "https://openai.com/favicon.ico" in meta.logo_candidates
    assert all("clearbit.com" not in c for c in meta.logo_candidates)


def test_parse_brand_meta_skips_empty_duplicate_meta():
    html = (
        "<html><head>"
        '<meta property="og:image" content="">'
        '<meta property="og:image" content="https://example.com/real.png">'
        "</head></html>"
    )
    meta = parse_brand_meta(html, "https://example.com")
    assert meta.hero_candidates == ["https://example.com/real.png"]


def test_fetch_brand_info_never_raises_on_unexpected_errors(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(branding, "fetch_url", boom)
    meta = fetch_brand_info("https://example.com/")
    assert "https://example.com/favicon.ico" in meta.logo_candidates


def test_enrich_worker_skips_preview_capture_when_disabled(monkeypatch):
    from app.workers import branding as worker

    sent: list[str] = []
    monkeypatch.setattr(worker, "_enrich_brand_meta", lambda _id: None)
    monkeypatch.setattr(worker.capture_brand_preview, "send", lambda mid: sent.append(mid))

    worker.enrich_monitor_brand.fn("m1", capture_preview=False)
    assert sent == []
    worker.enrich_monitor_brand.fn("m2")
    assert sent == ["m2"]


def test_enqueue_brand_enrichment_for_is_best_effort(monkeypatch):
    from app.workers import branding as worker

    calls: list[tuple] = []

    def send(*args):
        calls.append(args)
        if args[0] == "bad":
            raise RuntimeError("redis down")

    monkeypatch.setattr(worker.enrich_monitor_brand, "send", send)
    worker.enqueue_brand_enrichment_for(["bad", "ok"], capture_preview=False)
    assert calls == [("bad", False), ("ok", False)]


def test_is_unsafe_svg_and_download_reject_active_svg(monkeypatch):
    from types import SimpleNamespace

    safe = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>'
    unsafe = (
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(document.domain)</script></svg>'
    )
    entity = b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg/>'

    assert not branding.is_unsafe_svg(safe)
    assert branding.is_unsafe_svg(unsafe)
    assert branding.is_unsafe_svg(entity)
    assert branding.is_unsafe_svg(
        b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)">x</a></svg>'
    )
    assert branding.is_unsafe_svg(
        b'<svg xmlns="http://www.w3.org/2000/svg"><circle onload="evil()"/></svg>'
    )
    assert not branding.is_unsafe_svg(b"\x89PNG\r\n\x1a\nnot-svg-bytes")

    monkeypatch.setattr(
        branding,
        "fetch_binary",
        lambda *_a, **_k: SimpleNamespace(
            status_code=200,
            content=unsafe,
            content_type="image/svg+xml",
        ),
    )
    assert branding._download_image("https://example.com/logo.svg") is None


def test_store_brand_assets_keeps_live_preview(monkeypatch):
    """Re-scraping logo/hero must not drop the captured live page preview."""
    from types import SimpleNamespace
    from uuid import uuid4

    monkeypatch.setattr(branding, "_download_image", lambda *_a, **_k: None)
    monitor = SimpleNamespace(
        id=uuid4(),
        brand={
            "preview_path": "brand-assets/x/preview.png",
            "preview_at": "2026-01-01T00:00:00+00:00",
        },
    )

    brand = branding.store_brand_assets(monitor, branding.BrandMeta(title="Example"))

    assert brand["preview_path"] == "brand-assets/x/preview.png"
    assert brand["preview_at"] == "2026-01-01T00:00:00+00:00"


def test_store_live_preview_stores_viewport_screenshot(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import visual

    calls: dict = {}

    def fake_capture(url, **kwargs):
        calls["capture"] = (url, kwargs)
        return SimpleNamespace(png_bytes=b"png-bytes")

    def fake_put(*, key, data, content_type):
        calls["put"] = (key, data, content_type)

    monkeypatch.setattr(
        branding,
        "resolve_brand_preview_target",
        lambda url, **_k: url,
    )
    monkeypatch.setattr(visual, "capture_with_provider_fallback", fake_capture)
    monkeypatch.setattr(branding, "put_bytes", fake_put)
    monitor_id = uuid4()

    key = branding.store_live_preview_with_meta(monitor_id, "https://blog.cloudflare.com")[0]

    assert key.startswith(f"brand-assets/{monitor_id}/preview-")
    assert key.endswith(".png")
    assert calls["capture"][0] == "https://blog.cloudflare.com"
    assert calls["capture"][1]["full_page"] is False
    assert calls["put"] == (key, b"png-bytes", "image/png")


def test_store_live_preview_skips_non_html_without_homepage(monkeypatch):
    from uuid import uuid4

    monkeypatch.setattr(branding, "resolve_brand_preview_target", lambda *_a, **_k: None)
    assert (
        branding.store_live_preview_with_meta(
            uuid4(), "https://api.github.com/repos/python/cpython", mode="json_field"
        )[0]
        is None
    )


def test_fetch_brand_info_rss_falls_back_to_linked_html_homepage(monkeypatch):
    from app.services.fetcher import FetchResult

    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>Cloudflare Blog</title>
      <link>https://blog.cloudflare.com/</link>
      <description>Latest posts from Cloudflare</description>
    </channel></rss>"""
    html = (
        '<html><head><meta property="og:image" content="https://blog.cloudflare.com/og.png">'
        '<link rel="icon" href="/favicon.png"></head></html>'
    )

    def fake_fetch(url, **_kwargs):
        if url.endswith("/rss/"):
            return FetchResult(
                final_url=url,
                status_code=200,
                content=rss.encode(),
                text=rss,
                content_type="application/rss+xml",
                latency_ms=10,
            )
        return FetchResult(
            final_url="https://blog.cloudflare.com/",
            status_code=200,
            content=html.encode(),
            text=html,
            content_type="text/html; charset=utf-8",
            latency_ms=10,
        )

    monkeypatch.setattr(branding, "fetch_url", fake_fetch)
    meta = branding.fetch_brand_info("https://blog.cloudflare.com/rss/")
    assert meta.title == "Cloudflare Blog"
    assert meta.description == "Latest posts from Cloudflare"
    assert "https://blog.cloudflare.com/og.png" in meta.hero_candidates
    assert "https://blog.cloudflare.com/favicon.png" in meta.logo_candidates
    assert meta.from_fallback is False


def test_resolve_brand_preview_target_uses_html_homepage_for_sitemap_and_skips_api_json(
    monkeypatch,
):
    from app.services.fetcher import FetchResult

    def fake_fetch(url, **_kwargs):
        if url == "https://www.cloudflare.com/sitemap.xml":
            return FetchResult(
                final_url=url,
                status_code=200,
                content=b"<urlset/>",
                text="<urlset/>",
                content_type="application/xml",
                latency_ms=5,
            )
        if url == "https://www.cloudflare.com/":
            return FetchResult(
                final_url=url,
                status_code=200,
                content=b"<html><body>Home</body></html>",
                text="<html><body>Home</body></html>",
                content_type="text/html",
                latency_ms=5,
            )
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b'{"ok": true}',
            text='{"ok": true}',
            content_type="application/json",
            latency_ms=5,
        )

    monkeypatch.setattr(branding, "fetch_url", fake_fetch)
    assert (
        branding.resolve_brand_preview_target(
            "https://www.cloudflare.com/sitemap.xml", mode="site_links"
        )
        == "https://www.cloudflare.com/"
    )
    assert (
        branding.resolve_brand_preview_target(
            "https://api.github.com/repos/python/cpython", mode="json_field"
        )
        is None
    )


def test_store_brand_assets_preserves_previous_meta_on_fallback_and_omits_dead_logo_url(
    monkeypatch,
):
    from types import SimpleNamespace
    from uuid import uuid4

    monkeypatch.setattr(branding, "_download_image", lambda *_a, **_k: None)
    monitor = SimpleNamespace(
        id=uuid4(),
        brand={
            "title": "Hacker News",
            "description": "Links",
            "logo_path": "brand-assets/x/logo.svg",
            "logo_url": "https://news.ycombinator.com/y18.svg",
            "preview_path": "brand-assets/x/preview.png",
            "preview_at": "2026-01-01T00:00:00+00:00",
        },
    )
    preserved = branding.store_brand_assets(
        monitor,
        branding.BrandMeta(
            logo_candidates=["https://unavatar.io/news.ycombinator.com"],
            from_fallback=True,
        ),
    )
    assert preserved["title"] == "Hacker News"
    assert preserved["description"] == "Links"
    assert preserved["logo_path"] == "brand-assets/x/logo.svg"
    assert preserved["logo_url"] == "https://news.ycombinator.com/y18.svg"

    fresh_monitor = SimpleNamespace(id=uuid4(), brand=None)
    no_logo = branding.store_brand_assets(
        fresh_monitor,
        branding.BrandMeta(
            title="Example Domain",
            logo_candidates=["https://example.com/favicon.ico"],
            from_fallback=True,
        ),
    )
    assert no_logo["logo_path"] is None
    assert no_logo["logo_url"] is None


def test_resolve_brand_preview_target_allows_large_and_403_html_pages(monkeypatch):
    from app.services.fetcher import FetchError, FetchResult

    def large_html(_url, **_kwargs):
        raise FetchError("response_too_large", "too big", http_status=200)

    monkeypatch.setattr(branding, "fetch_url", large_html)
    assert (
        branding.resolve_brand_preview_target("https://example.com/big-page", mode="page_content")
        == "https://example.com/big-page"
    )

    def forbidden_root(url, **_kwargs):
        return FetchResult(
            final_url=url,
            status_code=403,
            content=b"Forbidden",
            text="Forbidden",
            content_type="text/html",
            latency_ms=5,
        )

    monkeypatch.setattr(branding, "fetch_url", forbidden_root)
    assert (
        branding.resolve_brand_preview_target("https://example.com/", mode="page_content")
        == "https://example.com/"
    )


def test_parse_feed_brand_meta_ignores_hub_and_xml_alternate_links():
    atom = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Example Engineering</title>
      <link rel="hub" href="https://pubsubhubbub.appspot.com/"/>
      <link rel="alternate" type="text/html" href="https://example.com/blog"/>
      <link rel="alternate" type="application/atom+xml" href="https://example.com/feed.atom"/>
      <link rel="self" href="https://example.com/feed.atom"/>
    </feed>"""
    meta, site_url = branding._parse_feed_brand_meta(atom, "https://example.com/feed.atom")
    assert meta.title == "Example Engineering"
    assert site_url == "https://example.com/blog"


def test_abs_rejects_non_http_schemes():
    assert branding._abs("https://example.com/a", "/b.png") == "https://example.com/b.png"
    assert branding._abs("https://example.com/a", "file:///etc/passwd") is None
    assert branding._abs("https://example.com/a", "ftp://example.com/logo.png") is None
    assert branding._abs("https://example.com/a", "javascript:alert(1)") is None
    assert branding._abs("https://example.com/a", "data:image/png;base64,abc") is None


def test_sniff_image_type_handles_large_svg_header_and_non_svg_xml():
    padded_svg = b"<!-- " + (b"x" * 700) + b' --><svg xmlns="http://www.w3.org/2000/svg"/>'
    assert branding.sniff_image_type(padded_svg) == ("svg", "image/svg+xml")

    plain_xml = b'<?xml version="1.0"?><error>not found</error>'
    assert branding.sniff_image_type(plain_xml) != ("svg", "image/svg+xml")


def test_brand_asset_keys_deduplicates_and_handles_none():
    assert branding.brand_asset_keys(None) == []
    assert branding.brand_asset_keys({}) == []
    assert branding.brand_asset_keys(
        {
            "logo_path": "brand-assets/1/logo.png",
            "hero_path": "brand-assets/1/logo.png",
            "preview_path": "brand-assets/1/preview.png",
            "title": "Ignore me",
        }
    ) == ["brand-assets/1/logo.png", "brand-assets/1/preview.png"]


def _png_bytes(width: int, height: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 80, 160)).save(buf, format="PNG")
    return buf.getvalue()


def test_store_brand_assets_omits_hero_url_when_download_fails(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    monkeypatch.setattr(branding, "_download_image", lambda *_a, **_k: None)
    monitor = SimpleNamespace(id=uuid4(), brand=None)
    brand = branding.store_brand_assets(
        monitor,
        branding.BrandMeta(
            title="Wikipedia",
            hero_candidates=["https://upload.wikimedia.org/403.png"],
        ),
    )
    assert brand["hero_path"] is None
    assert brand["hero_url"] is None


def test_store_brand_assets_rejects_tiny_icon_hero_and_keeps_wide_hero(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    tiny_png = _png_bytes(200, 200)
    wide_png = _png_bytes(1200, 630)
    monkeypatch.setattr(branding, "put_bytes", lambda **_k: None)

    monkeypatch.setattr(
        branding,
        "_download_image",
        lambda u, **_k: tiny_png if "200" in u else wide_png,
    )

    m_tiny = SimpleNamespace(id=uuid4(), brand=None)
    brand_tiny = branding.store_brand_assets(
        m_tiny,
        branding.BrandMeta(title="Python", hero_candidates=["https://example.com/200.png"]),
    )
    assert brand_tiny["hero_path"] is None
    assert brand_tiny["hero_url"] is None

    m_wide = SimpleNamespace(id=uuid4(), brand=None)
    brand_wide = branding.store_brand_assets(
        m_wide,
        branding.BrandMeta(
            title="Mixed",
            hero_candidates=["https://example.com/200.png", "https://example.com/banner.png"],
        ),
    )
    assert brand_wide["hero_path"].startswith(f"brand-assets/{m_wide.id}/hero-")
    assert brand_wide["hero_path"].endswith(".png")
    assert brand_wide["hero_url"] == "https://example.com/banner.png"


def test_download_image_rejects_non_image_and_unavatar_placeholder(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        branding,
        "fetch_binary",
        lambda *_a, **_k: SimpleNamespace(
            status_code=200,
            content=b'{"error":"not found"}',
            content_type="application/json",
        ),
    )
    assert branding._download_image("https://example.com/bad.png") is None

    unavatar_svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><title>unavatar</title></svg>'
    monkeypatch.setattr(
        branding,
        "fetch_binary",
        lambda *_a, **_k: SimpleNamespace(
            status_code=200,
            content=unavatar_svg,
            content_type="image/svg+xml",
        ),
    )
    assert branding._download_image("https://unavatar.io/api.github.com") is None


def test_logo_fallback_candidates_include_parent_domain_for_api_subdomains():
    candidates = branding._logo_fallback_candidates("https://api.github.com/repos/python/cpython")
    assert "https://www.google.com/s2/favicons?domain=api.github.com&sz=256" in candidates
    assert "https://www.google.com/s2/favicons?domain=github.com&sz=256" in candidates


def test_resolve_brand_preview_target_allows_timeout_and_503_but_raises_ssrf(monkeypatch):
    from app.services.fetcher import FetchError, FetchResult

    monkeypatch.setattr(
        branding,
        "fetch_url",
        lambda *_a, **_k: (_ for _ in ()).throw(FetchError("read_timeout", "timed out")),
    )
    assert (
        branding.resolve_brand_preview_target("https://slow.example.com/", mode="page_content")
        == "https://slow.example.com/"
    )

    monkeypatch.setattr(
        branding,
        "fetch_url",
        lambda url, **_k: FetchResult(
            final_url=url,
            status_code=503,
            content=b"Service Unavailable",
            text="Service Unavailable",
            content_type="text/html",
            latency_ms=5,
        ),
    )
    assert (
        branding.resolve_brand_preview_target("https://waf.example.com/", mode="page_content")
        == "https://waf.example.com/"
    )

    monkeypatch.setattr(
        branding,
        "fetch_url",
        lambda *_a, **_k: (_ for _ in ()).throw(FetchError("blocked_address", "blocked")),
    )
    try:
        branding.resolve_brand_preview_target("http://127.0.0.1/", mode="page_content")
        raise AssertionError("expected FetchError")
    except FetchError as exc:
        assert exc.code == "blocked_address"


def test_store_live_preview_with_meta_enables_public_assets_and_parses_html(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import visual

    calls: dict = {}

    def fake_capture(url, **kwargs):
        calls["capture"] = (url, kwargs)
        return SimpleNamespace(
            png_bytes=b"png-bytes",
            html="<html><head><title>Rendered SPA</title><meta name='description' content='SPA desc'></head></html>",
            final_url="https://app.example.com/",
        )

    monkeypatch.setattr(branding, "resolve_brand_preview_target", lambda url, **_k: url)
    monkeypatch.setattr(visual, "capture_with_provider_fallback", fake_capture)
    monkeypatch.setattr(branding, "put_bytes", lambda **_k: None)

    key, rendered_meta = branding.store_live_preview_with_meta(uuid4(), "https://app.example.com/")
    assert key is not None
    assert calls["capture"][1]["allow_public_assets"] is True
    assert calls["capture"][1]["extract_html"] is True
    assert rendered_meta is not None
    assert rendered_meta.title == "Rendered SPA"
    assert rendered_meta.description == "SPA desc"


def test_store_brand_assets_does_not_reuse_unvalidated_preserved_logo_as_hero(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    tiny_png = _png_bytes(32, 32)
    monkeypatch.setattr(branding, "_download_image", lambda *_a, **_k: tiny_png)
    monitor = SimpleNamespace(
        id=uuid4(),
        brand={
            "logo_path": "brand-assets/x/logo.png",
            "logo_url": "https://example.com/favicon.png",
        },
    )
    brand = branding.store_brand_assets(
        monitor,
        branding.BrandMeta(
            hero_candidates=["https://example.com/favicon.png"],
            from_fallback=True,
        ),
    )
    assert brand["logo_path"] == "brand-assets/x/logo.png"
    assert brand["hero_path"] is None
    assert brand["hero_url"] is None


def test_fetch_brand_info_subpage_backfills_missing_fields_from_homepage(monkeypatch):
    from app.services.fetcher import FetchResult

    subpage_html = "<html><head><title>Changelog</title></head><body>Updates</body></html>"
    home_html = (
        "<html><head>"
        '<meta property="og:title" content="Acme">'
        '<meta name="description" content="Acme cloud platform.">'
        '<meta property="og:image" content="https://acme.test/og.png">'
        '<link rel="icon" href="/logo.svg">'
        "</head></html>"
    )

    def fake_fetch(url, **_kwargs):
        if url == "https://acme.test/changelog":
            return FetchResult(
                final_url=url,
                status_code=200,
                content=subpage_html.encode(),
                text=subpage_html,
                content_type="text/html; charset=utf-8",
                latency_ms=5,
            )
        return FetchResult(
            final_url="https://acme.test/",
            status_code=200,
            content=home_html.encode(),
            text=home_html,
            content_type="text/html; charset=utf-8",
            latency_ms=5,
        )

    monkeypatch.setattr(branding, "fetch_url", fake_fetch)
    # Default (inline brand-info lookup) skips the extra homepage round-trip.
    inline_meta = branding.fetch_brand_info("https://acme.test/changelog")
    assert inline_meta.title == "Changelog"
    assert inline_meta.description is None

    # Worker / explicit refresh enables homepage backfill.
    meta = branding.fetch_brand_info("https://acme.test/changelog", backfill_homepage=True)
    assert meta.title == "Changelog"
    assert meta.description == "Acme cloud platform."
    assert "https://acme.test/og.png" in meta.hero_candidates
    assert "https://acme.test/logo.svg" in meta.logo_candidates


def test_fetch_brand_info_subpage_prefers_homepage_declared_logo_over_hero_fallback(monkeypatch):
    from app.services.fetcher import FetchResult

    subpage_html = (
        "<html><head>"
        "<title>Post</title>"
        '<meta name="description" content="Post summary">'
        '<meta property="og:image" content="https://acme.test/post-social.png">'
        "</head></html>"
    )
    home_html = (
        "<html><head>"
        '<link rel="icon" href="/brand-icon.svg">'
        '<meta property="og:image" content="https://acme.test/home-hero.png">'
        "</head></html>"
    )

    def fake_fetch(url, **_kwargs):
        html = subpage_html if url == "https://acme.test/blog/post" else home_html
        return FetchResult(
            final_url=url,
            status_code=200,
            content=html.encode(),
            text=html,
            content_type="text/html; charset=utf-8",
            latency_ms=5,
        )

    monkeypatch.setattr(branding, "fetch_url", fake_fetch)
    meta = branding.fetch_brand_info("https://acme.test/blog/post", backfill_homepage=True)
    assert meta.logo_candidates[0] == "https://acme.test/brand-icon.svg"


def test_fetch_brand_info_skips_homepage_backfill_on_shared_hosts(monkeypatch):
    from app.services.fetcher import FetchResult

    calls: list[str] = []

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b"<html><head><title>Q3 Roadmap Doc</title></head></html>",
            text="<html><head><title>Q3 Roadmap Doc</title></head></html>",
            content_type="text/html; charset=utf-8",
            latency_ms=5,
        )

    monkeypatch.setattr(branding, "fetch_url", fake_fetch)
    meta = branding.fetch_brand_info(
        "https://docs.google.com/document/d/123", backfill_homepage=True
    )
    assert meta.title == "Q3 Roadmap Doc"
    assert meta.description is None
    assert calls == ["https://docs.google.com/document/d/123"]


def test_store_brand_assets_deletes_superseded_extension_keys(monkeypatch):
    """Superseded keys are cleaned up only after the caller commits the merged brand."""
    from types import SimpleNamespace
    from uuid import uuid4

    png = _png_bytes(1200, 630)
    monitor_id = uuid4()
    previous = {
        "logo_path": f"brand-assets/{monitor_id}/logo.svg",
        "hero_path": f"brand-assets/{monitor_id}/hero.svg",
        "preview_path": f"brand-assets/{monitor_id}/preview.png",
        "preview_at": "2026-01-01T00:00:00+00:00",
    }
    monitor = SimpleNamespace(id=monitor_id, brand=dict(previous))
    deleted: list[str] = []
    monkeypatch.setattr(branding, "put_bytes", lambda **_k: None)
    monkeypatch.setattr(branding, "_download_image", lambda *_a, **_k: png)
    monkeypatch.setattr(branding, "delete_object", lambda key: deleted.append(key) or True)

    brand = branding.store_brand_assets(
        monitor,
        branding.BrandMeta(
            title="New",
            logo_candidates=["https://example.com/logo.png"],
            hero_candidates=["https://example.com/hero.png"],
        ),
    )

    assert brand["logo_path"].startswith(f"brand-assets/{monitor_id}/logo-")
    assert brand["hero_path"].startswith(f"brand-assets/{monitor_id}/hero-")
    # Uploads use per-write keys so a concurrent writer cannot be deleted.
    assert brand["logo_path"] != f"brand-assets/{monitor_id}/logo.svg"
    # store_brand_assets must not delete old objects before commit/merge.
    assert deleted == []
    # The live preview belongs to the monitor, not this refresh.
    assert brand["preview_path"] == f"brand-assets/{monitor_id}/preview.png"

    branding.delete_superseded_brand_assets(previous, brand)
    assert deleted == [
        f"brand-assets/{monitor_id}/logo.svg",
        f"brand-assets/{monitor_id}/hero.svg",
    ]


def test_capture_brand_preview_keeps_existing_logo_without_touching_shared_key(monkeypatch):
    """Backfilling a description must not upload or delete a shared logo.png key."""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.workers import branding as worker

    monitor_id = uuid4()
    old_logo = f"brand-assets/{monitor_id}/logo.svg"
    preview_key = f"brand-assets/{monitor_id}/preview.png"
    monitor = SimpleNamespace(
        id=monitor_id,
        url="https://example.com",
        mode="text",
        brand={
            "title": "Example",
            "logo_path": old_logo,
            "logo_url": "https://example.com/logo.svg",
        },
    )
    uploads: list[str] = []
    deletes: list[str] = []

    class _FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, _model, _id):
            return monitor

        def scalar(self, _stmt):
            return monitor

        def commit(self):
            pass

    rendered_meta = branding.BrandMeta(
        title="Example",
        description="Backfilled description",
        logo_candidates=["https://example.com/logo.png"],
    )
    png = _png_bytes(1200, 630)
    monkeypatch.setattr(worker, "SessionLocal", _FakeDB)
    monkeypatch.setattr(
        branding, "store_live_preview_with_meta", lambda *_a, **_k: (preview_key, rendered_meta)
    )
    monkeypatch.setattr(branding, "put_bytes", lambda **k: uploads.append(k["key"]))
    monkeypatch.setattr(branding, "_download_image", lambda *_a, **_k: png)
    monkeypatch.setattr(branding, "delete_object", lambda key: deletes.append(key) or True)

    worker.capture_brand_preview.fn(str(monitor_id))

    assert monitor.brand["logo_path"] == old_logo
    assert monitor.brand["description"] == "Backfilled description"
    assert monitor.brand["preview_path"] == preview_key
    # The backfill uploads nothing for a field the monitor already has, and it
    # never deletes the object the saved dict still points at.
    assert uploads == []
    assert deletes == []


def test_enrich_brand_meta_locks_the_row_before_replacing_the_brand(monkeypatch):
    """Overlapping enrichment jobs must serialize around the brand dict.

    Each upload gets its own storage key, so a job that commits second has to
    treat the dict the first job committed as ``previous``; otherwise the first
    job's uploads stay unreferenced in the bucket.
    """
    from types import SimpleNamespace
    from uuid import uuid4

    from app.workers import branding as worker

    monitor_id = uuid4()
    old_logo = f"brand-assets/{monitor_id}/logo-old.png"
    new_logo = f"brand-assets/{monitor_id}/logo-new.png"
    monitor = SimpleNamespace(
        id=monitor_id,
        url="https://example.com",
        brand={"logo_path": old_logo},
    )
    events: list[tuple[str, object]] = []

    class _FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, _model, _id):
            return monitor

        def refresh(self, _obj, *, with_for_update: bool = False):
            events.append(("refresh", with_for_update))

        def commit(self):
            events.append(("commit", monitor.brand.get("logo_path")))

        def rollback(self):
            events.append(("rollback", None))

    monkeypatch.setattr(worker, "SessionLocal", _FakeDB)
    monkeypatch.setattr(
        branding,
        "fetch_brand_info",
        lambda *_a, **_k: branding.BrandMeta(title="New title"),
    )
    monkeypatch.setattr(
        branding,
        "store_brand_assets",
        lambda _m, _meta: {"title": "New title", "logo_path": new_logo},
    )
    monkeypatch.setattr(
        branding,
        "delete_superseded_brand_assets",
        lambda previous, current: events.append(
            ("prune", (previous.get("logo_path"), current.get("logo_path")))
        ),
    )

    worker._enrich_brand_meta(str(monitor_id))

    # The row is locked (and re-read) before the brand dict is replaced.
    assert events[0] == ("refresh", True)
    assert events[1] == ("commit", new_logo)
    assert events[2] == ("prune", (old_logo, new_logo))
    assert monitor.brand == {"title": "New title", "logo_path": new_logo}


def test_enrich_brand_meta_cleans_new_uploads_when_commit_fails(monkeypatch):
    """If saving the new brand dict fails, delete only the newly uploaded keys."""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.workers import branding as worker

    monitor_id = uuid4()
    old_logo = f"brand-assets/{monitor_id}/logo-old.png"
    new_logo = f"brand-assets/{monitor_id}/logo-new.png"
    monitor = SimpleNamespace(
        id=monitor_id,
        url="https://example.com",
        brand={"logo_path": old_logo},
    )
    events: list[tuple[str, object]] = []

    class _FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, _model, _id):
            return monitor

        def refresh(self, _obj, *, with_for_update: bool = False):
            events.append(("refresh", with_for_update))

        def commit(self):
            raise RuntimeError("db write failed")

        def rollback(self):
            events.append(("rollback", None))

    monkeypatch.setattr(worker, "SessionLocal", _FakeDB)
    monkeypatch.setattr(
        branding,
        "fetch_brand_info",
        lambda *_a, **_k: branding.BrandMeta(title="New title"),
    )
    monkeypatch.setattr(
        branding,
        "store_brand_assets",
        lambda _m, _meta: {"title": "New title", "logo_path": new_logo},
    )
    monkeypatch.setattr(
        branding,
        "delete_superseded_brand_assets",
        lambda previous, current: events.append(
            ("prune", (previous.get("logo_path"), current.get("logo_path")))
        ),
    )

    worker._enrich_brand_meta(str(monitor_id))

    # On rollback, previous=new_brand and current=previous_brand so only new_logo is deleted.
    assert events == [
        ("refresh", True),
        ("rollback", None),
        ("prune", (new_logo, old_logo)),
    ]


def test_capture_brand_preview_deletes_upload_when_monitor_url_changed(monkeypatch):
    """A discarded capture must delete its freshly uploaded preview key."""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.workers import branding as worker

    monitor_id = uuid4()
    preview_key = f"brand-assets/{monitor_id}/preview-stale.png"
    reads = 0
    deletes: list[str] = []

    class _FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, _model, _id):
            return SimpleNamespace(
                id=monitor_id,
                url="https://old.example.com",
                mode="text",
                brand={},
            )

        def scalar(self, _stmt):
            nonlocal reads
            reads += 1
            return SimpleNamespace(
                id=monitor_id,
                url="https://new.example.com",
                mode="text",
                brand={},
            )

        def commit(self):
            raise AssertionError("stale preview must not commit")

    monkeypatch.setattr(worker, "SessionLocal", _FakeDB)
    monkeypatch.setattr(
        branding,
        "store_live_preview_with_meta",
        lambda *_a, **_k: (preview_key, None),
    )
    monkeypatch.setattr(branding, "delete_object", lambda key: deletes.append(key) or True)

    worker.capture_brand_preview.fn(str(monitor_id))

    assert reads == 1
    assert deletes == [preview_key]


def test_is_unsafe_svg_edge_cases():
    # Legitimate text must not trigger false positives.
    assert (
        branding.is_unsafe_svg(b"<svg><title>Metadata: Logo &#169;</title><rect/></svg>") is False
    )
    # UTF-16 BOM, external CSS url() in attributes, nested style tail, and CSS escapes are blocked.
    assert branding.is_unsafe_svg(b"\xff\xfe<\x00s\x00v\x00g\x00/\x00>\x00") is True
    assert branding.is_unsafe_svg(b'<svg><rect fill="url(https://evil/x)"/></svg>') is True
    assert (
        branding.is_unsafe_svg(b"<svg><style><g/>.a{background:url(https://evil/x)}</style></svg>")
        is True
    )
    assert (
        branding.is_unsafe_svg(b"<svg><style>.a{background:\\75rl(https://evil)}</style></svg>")
        is True
    )


def test_enrich_monitor_brand_uses_populate_existing_on_for_update(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    import pytest
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.routers import monitors as monitors_router

    ws_id = uuid4()
    mon_id = uuid4()
    monitor = SimpleNamespace(id=mon_id, workspace_id=ws_id, url="https://example.com", brand={})
    seen_opts: list[dict[str, object]] = []

    class _FakeDB:
        def scalar(self, stmt):
            seen_opts.append(dict(stmt.get_execution_options()))
            return None

    monkeypatch.setattr(monitors_router, "_get_monitor", lambda *_a: monitor)
    monkeypatch.setattr(monitors_router, "fetch_brand_info", lambda *_a, **_k: branding.BrandMeta())
    monkeypatch.setattr(monitors_router, "store_brand_assets", lambda *_a: {})
    monkeypatch.setattr(monitors_router, "delete_superseded_brand_assets", lambda *_a: None)

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    with pytest.raises(HTTPException) as exc:
        monitors_router.enrich_monitor_brand(
            req,
            ws_id,
            mon_id,
            _FakeDB(),
            SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 404
    assert seen_opts and seen_opts[0].get("populate_existing") is True
