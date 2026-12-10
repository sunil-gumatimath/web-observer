import pytest

from app.services.extract import (
    ExtractionError,
    content_hash,
    extract_main_markdown,
    extract_markdown,
    extract_price,
    extract_text,
    normalize_text,
)


def test_normalize_collapses_whitespace() -> None:
    assert normalize_text("a  b\r\n\r\nc") == "a b\nc"


def test_page_content_strips_script() -> None:
    html = """
    <html><body>
      <script>secret()</script>
      <p>Hello</p>
      <style>.x{}</style>
    </body></html>
    """
    text = extract_text(html)
    assert "Hello" in text
    assert "secret" not in text


def test_extract_price_symbol() -> None:
    html = "<html><body><div class='price'>$9.99</div></body></html>"
    assert extract_price(html) == "USD 9.99"


def test_extract_price_code() -> None:
    # Code-led matches normalize to the same "CODE amount" shape as
    # symbol-led matches so hashes stay comparable across formats.
    html = "<html><body><span>19.99 EUR</span></body></html>"
    assert extract_price(html) == "EUR 19.99"


def test_extract_price_missing() -> None:
    try:
        extract_price("<html><body><p>no price here</p></body></html>")
        raise AssertionError("expected ExtractionError")
    except ExtractionError as exc:
        # Distinct code lets the pipeline treat a vanished price as a change.
        assert exc.code == "price_not_found"


def test_extract_price_does_not_merge_adjacent_numbers() -> None:
    """A strike-through/compare-at price next to the real one must not be
    concatenated into one fictitious amount by the amount regex."""
    html = "<html><body><p>Price $19.99 24.99 USD</p></body></html>"
    assert extract_price(html) == "USD 19.99"


# ---------------------------------------------------------------------------
# product_price hardening: script exclusion, EU formats, selector scoping
# ---------------------------------------------------------------------------


def test_extract_price_ignores_scripts_and_json_blobs() -> None:
    """A price inside <script> (JSON-LD / dataLayer) must not shadow the
    rendered price — scripts are decomposed before scanning."""
    html = """
    <html><head>
      <script type="application/ld+json">
        {"price": "999.00", "currency": "USD"}
      </script>
    </head><body>
      <span class="price">$19.99</span>
    </body></html>
    """
    assert extract_price(html) == "USD 19.99"


def test_extract_price_european_decimal_comma() -> None:
    html = "<html><body><span>19,99 \u20ac</span></body></html>"
    assert extract_price(html) == "EUR 19.99"


def test_extract_price_european_leading_symbol_grouping() -> None:
    html = "<html><body><span>\u20ac 1.299,00</span></body></html>"
    assert extract_price(html) == "EUR 1299.00"


def test_extract_price_symbol_after_number() -> None:
    html = "<html><body><span>1.200 \u00a5</span></body></html>"
    assert extract_price(html) == "JPY 1200"


def test_extract_price_css_selector_scopes_search() -> None:
    """An optional css_selector restricts the scan to the matching subtree."""
    html = (
        "<html><body>"
        "<span class='related'>$4.50</span>"
        "<div id='main'><span>$24.90</span></div>"
        "</body></html>"
    )
    assert extract_price(html, css_selector="#main") == "USD 24.90"
    # Without a selector the first match in DOM order wins.
    assert extract_price(html) == "USD 4.50"


def test_extract_price_ignore_selectors_remove_noise() -> None:
    html = (
        "<html><body><nav><span>$1.00</span></nav><span class='price'>$12.34</span></body></html>"
    )
    assert extract_price(html, ignore_selectors=["nav"]) == "USD 12.34"


def test_content_hash_stable() -> None:
    assert content_hash("hello") == content_hash("hello")
    assert content_hash("hello") != content_hash("world")
    assert len(content_hash("hello")) == 64


# ---------------------------------------------------------------------------
# page_content markdown: images survive extraction
# ---------------------------------------------------------------------------


def test_markdown_keeps_top_level_images() -> None:
    pytest.importorskip("markdownify")
    html = '<html><body><p>intro</p><img src="https://x.test/a.png" alt="A"></body></html>'
    md = extract_markdown(html)
    assert "![A](https://x.test/a.png)" in md


def test_markdown_keeps_images_inside_links_and_spans() -> None:
    """markdownify drops <img> nested in inline elements unless
    keep_inline_images_in includes those parents (linked logos/thumbnails)."""
    pytest.importorskip("markdownify")
    html = (
        "<html><body>"
        '<a href="/home"><img src="/logo.png" alt="Logo"></a>'
        "<span><img src='/icon.svg' alt='Icon'></span>"
        "</body></html>"
    )
    md = extract_markdown(html)
    assert "![Logo](/logo.png)" in md
    assert "![Icon](/icon.svg)" in md


# ---------------------------------------------------------------------------
# page_content main-content extraction (webdog useMainContentOnly parity)
# ---------------------------------------------------------------------------

_NAV_ARTICLE_HTML = """
<html><body>
  <nav>
    <a href="/">Home</a> | <a href="/about">About</a> | <a href="/login">Login</a>
  </nav>
  <header><img src="/logo.png" alt="Site logo"></header>
  <article>
    <h1>Why the moon is made of cheese</h1>
    <p>Astronomers have long suspected it. Recent lunar missions confirmed a
    high dairy content across every regolith sample collected since 1969,
    with brie dominating the southern craters and a hard aged cheddar
    near the north pole.</p>
    <p>The implications for pizza supply chains are profound. Scientists
    now believe mozzarella deposits may exist beneath the Tycho crater,
    though melting temperatures on the sunlit side remain a challenge.</p>
    <img src="/moon.jpg" alt="The moon">
  </article>
  <footer>© 2026 Example Corp · Privacy · Terms · Cookie preferences</footer>
</body></html>
"""


def test_main_markdown_strips_nav_and_boilerplate() -> None:
    pytest.importorskip("trafilatura")
    md = extract_main_markdown(_NAV_ARTICLE_HTML, base_url="https://example.test/")
    assert md is not None
    assert "cheese" in md.lower()
    # boilerplate gone
    assert "Privacy" not in md
    assert "Login" not in md


def test_main_markdown_keeps_article_images_and_resolves_relative_urls() -> None:
    pytest.importorskip("trafilatura")
    md = extract_main_markdown(_NAV_ARTICLE_HTML, base_url="https://example.test/a")
    assert md is not None
    assert "](https://example.test/moon.jpg)" in md


def test_main_markdown_falls_back_to_none_on_shell_page() -> None:
    """A page with no detectable article returns None so callers fall back."""
    pytest.importorskip("trafilatura")
    shell = "<html><body><div>hi</div><span>loading…</span></body></html>"
    assert extract_main_markdown(shell) is None


def test_cookie_consent_banner_does_not_eclipse_news_index() -> None:
    """A floating cookie modal must not be returned as main content over a card grid."""
    pytest.importorskip("trafilatura")
    html = """
    <html><body>
      <header><nav><a href="/">Home</a><a href="/news/">News</a></nav></header>
      <main>
        <h1>News</h1>
        <div class="grid">
          <a href="/index/post-1/"><h3>Introducing Model X</h3><time>Dec 5, 2026</time></a>
          <a href="/index/post-2/"><h3>Safety update</h3><time>Dec 3, 2026</time></a>
          <a href="/index/post-3/"><h3>API improvements</h3><time>Dec 1, 2026</time></a>
        </div>
      </main>
      <div role="dialog" aria-label="Cookie consent">
        <p>We use cookies</p>
        <p>We use cookies to help this site function, understand service usage, and support marketing efforts. Visit to change preferences anytime. View our <a href="https://example.test/policies/cookie-policy/">Cookie Policy</a> for more info.</p>
        <button>Accept all</button>
      </div>
      <footer><p>Example 2026</p></footer>
    </body></html>
    """
    assert extract_main_markdown(html, base_url="https://example.test/news/") is None
    fallback = extract_markdown(html)
    assert "Introducing Model X" in fallback
    assert "Safety update" in fallback
    assert "We use cookies" not in fallback


def test_cookie_banner_without_dialog_role_keeps_sibling_content() -> None:
    """A plain Tailwind-style cookie banner is stripped without dropping sibling content."""
    html = """
    <html><body>
      <div id="app">
        <div class="updates">
          <h2>Latest Releases</h2>
          <p>Release 2.4 shipped with faster streaming and improved tool support.</p>
        </div>
        <div class="fixed bottom-4 right-4">
          <p>We use cookies</p>
          <p>We use cookies to help this site function and understand service usage. View our <a href="/cookies">Cookie Policy</a>.</p>
          <button>Accept</button>
        </div>
      </div>
    </body></html>
    """
    md = extract_markdown(html)
    assert "Latest Releases" in md
    assert "Release 2.4" in md
    assert "We use cookies" not in md


def test_cookie_policy_article_is_preserved() -> None:
    """A real Cookie Policy page inside <main>/<article> is not stripped."""
    pytest.importorskip("trafilatura")
    paragraphs = "\n".join(
        f"<p>Section {i}: This cookie policy explains how we use cookies and similar storage technologies across our services for security, analytics, and session persistence.</p>"
        for i in range(1, 10)
    )
    html = f"""
    <html><body>
      <main><article>
        <h1>Cookie Policy</h1>
        <p>We use cookies to operate our services. Read our Cookie Policy below.</p>
        {paragraphs}
      </article></main>
    </body></html>
    """
    md = extract_main_markdown(html, base_url="https://example.test/policies/cookie-policy/")
    assert md is not None
    assert "Cookie Policy" in md
    assert "Section 5" in md


def test_markdown_strips_controls_video_fallback_and_keeps_card_spacing() -> None:
    """Card grids keep paragraph breaks, inline spacing, and drop buttons/video fallback."""
    pytest.importorskip("markdownify")
    html = """
    <html><body>
      <main>
        <h1>All</h1>
        <div role="toolbar">
          <button>Filter</button><button>Sort</button>
          <button>Switch cards to show Media</button>
        </div>
        <div class="grid">
          <div>
            <a href="/index/post-1/">
              <div><img src="https://example.test/cover.png" alt="Cover"></div>
              <div>Joint statement on security</div>
            </a>
            <div><span>Security</span><time>Dec 5, 2026</time></div>
          </div>
          <div>
            <a href="/index/post-2/">
              <div><video><p>Your browser does not support the video tag.</p></video></div>
              <div>Bringing dots to ChatGPT</div>
            </a>
            <div><span>Product</span><time>Dec 2, 2026</time></div>
          </div>
        </div>
        <button>Load more</button>
      </main>
    </body></html>
    """
    md = extract_markdown(html)
    assert "Filter" not in md
    assert "Switch cards" not in md
    assert "Load more" not in md
    assert "does not support the video tag" not in md
    assert "Security Dec 5, 2026" in md
    assert "Product Dec 2, 2026" in md
    assert "![Cover](https://example.test/cover.png) Joint statement on security" in md
    # Cards preserve paragraph breaks rather than collapsing into a single line/block
    assert "\n\n" in md


def test_cookie_policy_link_alone_does_not_strip_page_content() -> None:
    """A page containing only a Cookie Policy link is not a consent banner."""
    html = """
    <html><body>
      <div id="app">
        <h1>Pricing</h1>
        <p>Pro plan costs $29 per month.</p>
        <a href="/cookies">Cookie Policy</a>
      </div>
    </body></html>
    """
    md = extract_markdown(html)
    assert "Pricing" in md
    assert "Pro plan costs $29 per month." in md


def test_cookie_wrapper_preserves_unrelated_non_container_siblings() -> None:
    """Consent stripping removes only the notice child, keeping sibling headings/text."""
    html_p = """
    <html><body>
      <div id="app">
        <h2>Release 2.4</h2>
        <p>We use cookies to measure usage.</p>
      </div>
    </body></html>
    """
    md_p = extract_markdown(html_p)
    assert "Release 2.4" in md_p
    assert "We use cookies to measure usage." not in md_p

    html_nested = """
    <html><body>
      <div id="app">
        <span>Release 2.4</span>
        <div class="banner">We use cookies to measure usage.</div>
      </div>
    </body></html>
    """
    md_nested = extract_markdown(html_nested)
    assert "Release 2.4" in md_nested
    assert "We use cookies to measure usage." not in md_nested


def test_ignore_selector_removes_noise() -> None:
    html = """
    <html><body>
      <div class="cookie">Accept cookies</div>
      <main><p>Price $10</p></main>
    </body></html>
    """
    text = extract_text(html, ignore_selectors=[".cookie"])
    assert "Price $10" in text
    assert "cookies" not in text.lower()


def test_ignore_regex_strips_timestamps() -> None:
    html = "<html><body><p>Hello</p><p>Updated 2026-07-10 12:00</p></body></html>"
    text = extract_text(html, ignore_regexes=[r"Updated .*"])
    assert "Hello" in text
    assert "2026" not in text
