"""Regression tests for end-to-end feed, sitemap, and security_scan fixes."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

import app.services.security_scan as ss
from app.config import Settings
from app.services import sitemap
from app.services.ai_summary import _system_prompt, classify_heuristic
from app.services.fetcher import FetchError
from app.services.rss import extract_rss_items
from app.services.sitemap import SitemapError, discover_sitemap_urls, sitemap_monitor_urls
from app.services.structured import list_to_normalized

EMPTY_INDEX = '<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></sitemapindex>'
EMPTY_URLSET = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>'


# ---------------------------------------------------------------------------
# 1) site_links / sitemap discovery fixes
# ---------------------------------------------------------------------------


def test_empty_sitemapindex_reports_sitemap_empty_and_skips_robots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched: list[str] = []

    def fake_fetch(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
        fetched.append(url)
        if url == "https://example.com/sitemap.xml":
            return EMPTY_INDEX
        if url == "https://example.com/robots.txt":
            return "Sitemap: https://example.com/other.xml\n"
        raise SitemapError("http_error", "HTTP 404")

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)

    with pytest.raises(SitemapError) as exc:
        discover_sitemap_urls("https://example.com/", timeout_seconds=5)

    assert exc.value.code == "sitemap_empty"
    assert "https://example.com/robots.txt" not in fetched


def test_nested_empty_sitemapindex_reports_sitemap_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_index = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.com/nested.xml</loc></sitemap>
</sitemapindex>"""

    def fake_fetch(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
        if url == "https://example.com/sitemap.xml":
            return parent_index
        if url == "https://example.com/nested.xml":
            return EMPTY_INDEX
        raise SitemapError("http_error", "HTTP 404")

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)

    with pytest.raises(SitemapError) as exc:
        discover_sitemap_urls("https://example.com/", timeout_seconds=5)

    assert exc.value.code == "sitemap_empty"


def test_partial_child_failure_with_empty_sibling_is_no_sitemap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index_xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.com/empty.xml</loc></sitemap>
  <sitemap><loc>https://example.com/broken.xml</loc></sitemap>
</sitemapindex>"""

    def fake_fetch(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
        if url == "https://example.com/sitemap.xml":
            return index_xml
        if url == "https://example.com/empty.xml":
            return EMPTY_URLSET
        raise SitemapError("http_error", "HTTP 500")

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)

    with pytest.raises(SitemapError) as exc:
        discover_sitemap_urls("https://example.com/", timeout_seconds=5)

    assert exc.value.code == "no_sitemap"


def test_timed_out_child_after_empty_sibling_is_not_reported_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index_xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.com/empty.xml</loc></sitemap>
  <sitemap><loc>https://example.com/slow.xml</loc></sitemap>
</sitemapindex>"""
    clock = {"t": 0.0}

    def fake_fetch(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
        if url == "https://example.com/sitemap.xml":
            clock["t"] += 1.0
            return index_xml
        if url == "https://example.com/sitemap_index.xml":
            raise SitemapError("http_error", "HTTP 404")
        if url == "https://example.com/empty.xml":
            clock["t"] += 5.0
            return EMPTY_URLSET
        raise AssertionError(f"Unexpected fetch after timeout: {url}")

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)
    monkeypatch.setattr(sitemap.time, "monotonic", lambda: clock["t"])

    with pytest.raises(SitemapError) as exc:
        discover_sitemap_urls(
            "https://example.com/",
            timeout_seconds=8,
            total_timeout_seconds=5.0,
        )

    assert exc.value.code == "no_sitemap"


def test_sitemap_monitor_urls_passes_bounded_total_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_discover(base_url: str, **kwargs: Any) -> list[str]:
        seen.update(kwargs)
        return ["https://example.com/a"]

    monkeypatch.setattr(sitemap, "discover_sitemap_urls", fake_discover)

    urls = sitemap_monitor_urls("https://example.com/", timeout_seconds=120)
    assert urls == ["https://example.com/a"]
    assert isinstance(seen["total_timeout_seconds"], float)
    assert 0 < seen["total_timeout_seconds"] < 120.0


def test_explicit_xml_path_failure_does_not_fall_back_to_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched: list[str] = []

    def fake_fetch(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
        fetched.append(url)
        if url == "https://example.com/blog/sitemap.xml":
            raise SitemapError("http_error", "HTTP 500")
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://example.com/root-page</loc></url>"
            "</urlset>"
        )

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)

    with pytest.raises(SitemapError) as exc:
        discover_sitemap_urls("https://example.com/blog/sitemap.xml", timeout_seconds=5)

    assert exc.value.code == "no_sitemap"
    assert fetched == ["https://example.com/blog/sitemap.xml"]


def test_non_xml_subpath_still_falls_back_to_root_sitemap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_fetch(url: str, *, timeout_seconds: int, max_bytes: int) -> str:
        if url == "https://example.com/blog":
            return "<html><body>Blog landing page</body></html>"
        if url == "https://example.com/sitemap.xml":
            return (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<url><loc>https://example.com/blog/post-1</loc></url>"
                "</urlset>"
            )
        raise SitemapError("http_error", "HTTP 404")

    monkeypatch.setattr(sitemap, "_fetch_text", fake_fetch)

    urls = discover_sitemap_urls("https://example.com/blog", timeout_seconds=5)
    assert urls == ["https://example.com/blog/post-1"]


# ---------------------------------------------------------------------------
# 2) rss_feed extraction fixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("declared_encoding", ["ISO-8859-1", "UTF-16"])
def test_rss_handles_non_utf8_xml_prolog_on_decoded_str(declared_encoding: str) -> None:
    feed = (
        f'<?xml version="1.0" encoding="{declared_encoding}"?>'
        "<rss version='2.0'><channel>"
        "<item><title>Café — Release</title><link>https://example.com/cafe</link></item>"
        "</channel></rss>"
    )
    assert extract_rss_items(feed) == ["[Café — Release](https://example.com/cafe)"]


def test_rss_ignores_extension_namespace_item_and_entry_elements() -> None:
    rss = (
        '<rss version="2.0" xmlns:ext="http://example.com/ext">'
        "<channel>"
        "<item><title>Real item</title><link>https://example.com/real</link>"
        "<ext:item><title>Nested ext item</title><link>https://example.com/fake</link></ext:item>"
        "</item>"
        "<ext:item><title>Sibling ext item</title><link>https://example.com/fake2</link></ext:item>"
        "</channel></rss>"
    )
    assert extract_rss_items(rss) == ["[Real item](https://example.com/real)"]

    atom = (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:ext="http://example.com/ext">'
        "<entry><title>Real entry</title><link href='https://example.com/a'/></entry>"
        "<ext:entry><title>Ext entry</title><link href='https://example.com/ext'/></ext:entry>"
        "</feed>"
    )
    assert extract_rss_items(atom) == ["[Real entry](https://example.com/a)"]


def test_rss_non_url_guid_without_link_is_not_formatted_as_markdown_link() -> None:
    rss = (
        "<rss version='2.0'><channel>"
        "<item><title>Release 1.2</title><guid isPermaLink='false'>release-1.2</guid></item>"
        "<item><title>Permalink item</title><guid>https://example.com/r2</guid></item>"
        "</channel></rss>"
    )
    plain = extract_rss_items(rss)
    assert plain == ["Release 1.2", "[Permalink item](https://example.com/r2)"]
    assert list_to_normalized(plain) == "- Release 1.2\n- [Permalink item](https://example.com/r2)"

    with_id = extract_rss_items(rss, include_identity=True)
    assert with_id[0] == "Release 1.2<!--mtw-id:release-1.2-->"


def test_atom_non_url_id_without_link_is_not_formatted_as_markdown_link() -> None:
    atom = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<entry><title>Atom note</title><id>tag:example.com,2026:note-1</id></entry>"
        "</feed>"
    )
    assert extract_rss_items(atom) == ["Atom note"]
    assert extract_rss_items(atom, include_identity=True) == [
        "Atom note<!--mtw-id:tag%3Aexample.com%2C2026%3Anote-1-->"
    ]


# ---------------------------------------------------------------------------
# 3) security_scan & ai_summary fixes
# ---------------------------------------------------------------------------


def test_scan_digest_text_deduplicates_servers_and_asns() -> None:
    payload = {
        "verdicts": {"overall": {"malicious": False, "categories": [], "tags": []}},
        "task": {"apexDomain": "example.com"},
        "lists": {
            "servers": ["cloudflare", "nginx", "cloudflare"],
            "asns": ["13335", "15169", "13335"],
            "certificates": [],
        },
        "meta": {"processors": {"wappa": {"data": []}}},
    }
    lines = ss.scan_digest_text(payload).splitlines()
    assert lines.count("server=cloudflare") == 1
    assert lines.count("server=nginx") == 1
    assert lines.count("asn=13335") == 1
    assert lines.count("asn=15169") == 1


def test_ai_summary_classifies_and_prompts_security_scan() -> None:
    assert classify_heuristic("+ malicious=true\n- malicious=false", mode="security_scan") == (
        "security"
    )
    assert classify_heuristic("+ tech=WordPress", mode="security_scan") == "security"
    assert "Mode=security_scan" in _system_prompt(mode="security_scan", has_watch=False)


def test_scan_url_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.security_scan.get_settings",
        lambda: Settings(
            app_env="test",
            cloudflare_account_id="acct-1",
            cloudflare_urlscanner_token="tok-1",
        ),
    )
    monkeypatch.setattr(
        "app.services.security_scan.validate_url_for_fetch",
        lambda url, resolve_dns=True: type("V", (), {"url": url})(),
    )
    monkeypatch.setattr(ss.time, "sleep", lambda _s: None)

    poll_responses = [
        httpx.Response(404),
        httpx.Response(
            200,
            json={
                "task": {
                    "status": "finished",
                    "apexDomain": "example.com",
                    "reportURL": "https://dash.cloudflare.com/scan/123",
                },
                "verdicts": {"overall": {"malicious": False, "categories": [], "tags": []}},
                "lists": {"servers": ["cloudflare"], "asns": ["13335"], "certificates": []},
                "meta": {"processors": {"wappa": {"data": [{"app": "Cloudflare"}]}}},
            },
        ),
    ]

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> httpx.Response:
            assert url.endswith("/accounts/acct-1/urlscanner/v2/scan")
            return httpx.Response(200, json={"uuid": "12345678-1234-5678-1234-567812345678"})

        def get(self, url: str, **kwargs: object) -> httpx.Response:
            assert url.endswith(
                "/accounts/acct-1/urlscanner/v2/result/12345678-1234-5678-1234-567812345678"
            )
            return poll_responses.pop(0)

    monkeypatch.setattr(ss.httpx, "Client", FakeClient)

    result = ss.scan_url("https://example.com/", timeout_seconds=30, max_response_bytes=10_000)
    assert result.status_code == 200
    assert result.final_url == "https://dash.cloudflare.com/scan/123"
    assert result.content_type == "text/plain; charset=utf-8"
    assert "malicious=false" in result.text
    assert "tech=Cloudflare" in result.text


def test_scan_url_rejects_ssrf_before_http_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.security_scan.get_settings",
        lambda: Settings(
            app_env="test",
            cloudflare_account_id="acct-1",
            cloudflare_urlscanner_token="tok-1",
        ),
    )

    def fail_client(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("httpx.Client must not be constructed for blocked URLs")

    monkeypatch.setattr(ss.httpx, "Client", fail_client)

    with pytest.raises(FetchError) as exc:
        ss.scan_url("http://127.0.0.1/admin", timeout_seconds=30, max_response_bytes=10_000)
    assert exc.value.code == "blocked_address"


def test_scan_url_enforces_max_response_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.security_scan.get_settings",
        lambda: Settings(
            app_env="test",
            cloudflare_account_id="acct-1",
            cloudflare_urlscanner_token="tok-1",
        ),
    )
    monkeypatch.setattr(
        "app.services.security_scan.validate_url_for_fetch",
        lambda url, resolve_dns=True: type("V", (), {"url": url})(),
    )

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def post(self, *_args: object, **_kwargs: object) -> httpx.Response:
            return httpx.Response(200, json={"uuid": "12345678-1234-5678-1234-567812345678"})

        def get(self, *_args: object, **_kwargs: object) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "task": {"status": "finished", "apexDomain": "example.com"},
                    "verdicts": {"overall": {"malicious": False, "categories": [], "tags": []}},
                    "lists": {"servers": ["cloudflare"], "asns": ["13335"], "certificates": []},
                    "meta": {"processors": {"wappa": {"data": []}}},
                },
            )

    monkeypatch.setattr(ss.httpx, "Client", FakeClient)

    with pytest.raises(FetchError) as exc:
        ss.scan_url("https://example.com/", timeout_seconds=30, max_response_bytes=10)
    assert exc.value.code == "response_too_large"
