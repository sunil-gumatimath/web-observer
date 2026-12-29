# Monitoring modes

Web Observer supports **10 monitoring modes**. The authoritative list lives in
`backend/app/models/entities.py` (`MonitorMode` / `MONITOR_MODES`); the UI
mirror is `frontend/src/lib/modes.ts` (`MONITOR_MODE_OPTIONS`). Each side has a
regression test with its own hard-coded copy of the ten modes
(`backend/tests/test_monitor_modes_regression.py` and
`frontend/src/lib/modes.test.ts`). Nothing cross-checks the two lists, so a
change to one must be mirrored by hand.

Every mode answers the same question, *what did you extract from the URL, and
what counts as a change?*, but they extract different things and diff them
differently.

---

## Mode matrix

| Mode | Extracts | Diff shape | Fetch path | `css_selector` | Value chart | Thresholds |
| ---- | -------- | ---------- | ---------- | -------------- | ----------- | ---------- |
| `page_content` | Main content rendered to markdown (falling back to whole page), or raw plain-text files (`robots.txt`, `llms.txt`, YAML, CSV) | Line-by-line unified diff | HTTP or browser (`wait_selector` optional) | optional | no | `percent_change`, `min_diff_chars`, `keyword_*`, `regex_*` |
| `site_links` | Sitemap URL inventory | Item set (added / removed URLs) | **plain HTTP only** | no | no | `list_min_added`, `list_min_removed` |
| `product_price` | First price-like token, normalized (e.g. `USD 19.99`), optionally with stock availability | Value change | HTTP or browser | optional (price scope) | **yes** | `track_stock`, `price_below`, `price_above`, `percent_change` |
| `list_items` | CSS-selector matches as `[text](href)` | Item set (added / removed) | HTTP or browser (`wait_selector` optional) | **required** | no | `list_min_added`, `list_min_removed` |
| `json_field` | One value or array projection (`$.items[*].price`) at a JSONPath-style path | Value change | HTTP (`GET`/`POST` + encrypted headers) | **required** (JSON path) | **yes** | `value_below`, `value_above`, `percent_change` |
| `rss_feed` | RSS/Atom item list, matched on GUID/link | Item set (added / removed entries) | **plain HTTP only** | no | no | `list_min_added`, `list_min_removed` |
| `readme` | `README.md` of a GitHub repo (default branch or `/tree/<branch>`) | Line-by-line markdown diff | **plain HTTP only** | no | no | common only |
| `visual` | Full-page or clipped screenshot, perceptual hash + pixel-diff overlay | Screenshot similarity (pHash) | **browser only** (`wait_selector` & `ignore_selectors` masks) | optional (clip region) | no | common only (no regex/keyword filters) |
| `security_scan` | Cloudflare URL Scanner verdict + technology inventory | Item set (added / removed facts) | **Cloudflare edge only** | no | no | common + `list_min_added`, `list_min_removed` |
| `html_meta` | Title, allow-listed meta tags, canonical/alternate links, JSON-LD types, external script URLs | Item set (added / removed facts) | **plain HTTP only** | no | no | common + `list_min_added`, `list_min_removed` |

**"plain HTTP only"** means `js_required` is rejected at the schema layer
(`backend/app/schemas.py`) and the workers bounce the job back onto the HTTP
queue as defence in depth. Playwright would snapshot the wrong content for a
sitemap, a feed, a README file, or an edge-rendered scan.

### Thresholds available to every mode

These keys are accepted on any monitor, on top of the per-mode keys above
(`backend/app/services/conditional.py`, `frontend/src/lib/thresholds.ts`):

| Key | Effect |
| --- | ------ |
| `min_diff_chars` | Minimum size of the change. For `visual` it means the **perceptual distance** (pHash, or aHash for legacy snapshots) instead of a character count, and it *is* the comparison threshold, so a larger value means a coarser comparison (fewer alerts), the opposite direction to the other modes. |
| `keyword_must_include` | New content must contain at least one comma-separated plain keyword/phrase (case-insensitive). |
| `keyword_must_exclude` | If new content contains any comma-separated plain keyword/phrase, suppress the alert. |
| `regex_must_match` | The new content must match this pattern, otherwise the change is held back. |
| `regex_must_not_match` | If the new content matches this pattern, the change is held back. |
| `cooldown_minutes` | Quiet period after a signal alert, no further notifications for this monitor. |
| `flap_window_minutes` + `flap_max_alerts` | Flapping guard: when this many signal changes fire inside the window, alerts are bundled. |

One caveat:

- The regex **and keyword** filters are **not offered for `visual` mode** in the UI and are skipped at runtime (the `mode != "visual"` gate in `should_alert`); a screenshot's content is a hash, so a content regex/keyword can never match it.
- For `visual`, `min_diff_chars` is a *perceptual distance* threshold, not a
  minimum edit size, so it runs in the opposite direction: a **larger** value
  tolerates more visual drift before alerting (fewer alerts), while a smaller
  value makes the comparison more sensitive. Without it, the global
  `VISUAL_AHASH_THRESHOLD` / `VISUAL_PHASH_THRESHOLD` defaults apply.
---

## The modes in detail

### `page_content`

The default. Fetches the page, detects and converts its main content to
markdown, and falls back to the whole body when main content cannot be
identified. When the server returns a line-oriented plain-text response
(`text/plain`, `text/markdown`, `text/csv`, `text/yaml`, e.g. `robots.txt` or
`llms.txt`), the text is preserved cleanly without HTML parsing while still
applying `ignore_regexes`. When an optional `css_selector` is set on HTML pages,
extraction is scoped to matching elements instead of the whole page, and
JS-rendered monitors can set `wait_selector` to wait for SPA nodes first.

- Use **Ignore selectors** / **Ignore regexes** to hide cookie banners, ad
  slots, and CSRF tokens so they don't fire false alerts.
- Enable `js_required` for SPAs, the page is then rendered in a real browser
  (Playwright) and the **browser worker** must be running.
- Thresholds: `percent_change` (edited characters as a share of the longer
  snapshot; same-length rewrites count), `min_diff_chars`,
  `keyword_must_include` / `keyword_must_exclude`, and the two regex filters
  (plus common cooldown/flapping guards).
- When a page is served by the Context.dev fallback the input is already
  cleaned Markdown, so `ignore_selectors` cannot be applied there, only
  `ignore_regexes` are. Ignore selectors always apply to the normal HTTP and
  browser fetches.

### `site_links`

Fetches a sitemap and watches the URL inventory. Added and removed URLs are
reported as a set diff, so re-ordering the sitemap is not a change.

- Point the monitor at `https://example.com/sitemap.xml`. A URL with a path
  (`https://example.com/blog/sitemap.xml`) is tried first and only then the
  site's `/sitemap.xml` / `/sitemap_index.xml`, so a sub-site sitemap is
  watched instead of the root one.
- When the sitemap still exists but lists no pages, the check reports **every
  URL removed** instead of failing. A sitemap that cannot be fetched at all
  stays a `sitemap_error` failure.
- `js_required` is rejected.

### `product_price`

Scans the page for the first price-like token and normalizes it
(`$19.99` → `USD 19.99`). Reports the price and currency when either changes.

- Defaults to a **daily** schedule when created via the **Product price** starter template — price pages rarely move faster than that and each browser check burns quota.
- Use the optional CSS selector to scope the price search
  (e.g. `#price, .product-price`) and **Ignore selectors** to drop noisy
  cross-sell blocks. Both are honoured locally first, and the optional
  Context.dev structured-price provider is only consulted when unscoped (or if
  a scoped selector finds nothing).
- Gets a **value-history chart** on the monitor page.
- Enable **Track stock availability** (`track_stock`) in alert rules to also detect `In stock` / `Out of stock` / `Pre-order` transitions (even if the price stays unchanged or hides when sold out).
- Thresholds: `track_stock`, `price_below`, `price_above`, `percent_change`.

### `list_items`

Watches a list of elements (blog entries, changelog items, headings) and
reports what was added or removed, as clickable links.

- The **CSS selector is required** (e.g. `.post-list li a`). Use the
  point-and-click **selector picker** on the New/Edit monitor form to write it
  for you, and **Ignore selectors** to strip noisy badges or timestamps inside
  items.
- Thresholds: `list_min_added`, `list_min_removed`, e.g. alert only when at
  least 3 entries were added.

### `json_field`

Watches one value inside a JSON response.

- The **JSON path is required** (e.g. `$.data.price`, `$.results[0].status`, `$.items[*].price`).
- Supports `GET` or `POST` (with `request_body` for GraphQL / RPC JSON payloads) and encrypted custom `request_headers` (`Authorization`, `X-API-Key`, etc. — stripped automatically on cross-origin redirects and never exposed in read/export payloads).
- The URL must return JSON.
- Scalar numeric values get a **value-history chart** and support numeric thresholds (`value_below`, `value_above`, `percent_change`); `[*]` wildcard array projections are for change tracking / keyword rules only and do not chart a single series.

### `rss_feed`

Fetches an RSS or Atom feed and watches the item list. Entries are matched on
GUID (falling back to link), so a feed that re-orders or re-dates existing
entries is not a change.

- A feed that still parses but lists no entries is reported as **every entry
  removed**, not as a failing run.
- `js_required` is rejected.

### `readme`

Watches the `README.md` of a GitHub repository, on the default branch, or
pinned to a specific one via `/tree/<branch>` / `/blob/<branch>/...` URLs.

- Accepts the `owner/repo` shorthand (`vercel/next.js`) or a full GitHub URL.
- Diffs render as GitHub-style markdown, so code fences and nested lists stay
  intact.
- The fetcher hits the GitHub API first (1 request, `ref`-pinned to the
  parsed branch hint when there is one, else the repo's default branch) and
  falls back to raw probes bounded by a wall-clock budget so a dead CDN can
  never push the fetch past the worker's time limit.
- `js_required` is rejected.

### `visual`

Renders the page in a browser and compares screenshots perceptually.

- Forces `js_required` and `screenshots_enabled`, the browser worker is
  required.
- Comparison uses a **DCT pHash** (256-bit, `VISUAL_PHASH_THRESHOLD=8` bits of
  hamming distance). Snapshots captured before the pHash path existed still use
  the legacy 64-bit aHash (`VISUAL_AHASH_THRESHOLD=5`).
- The optional CSS selector clips the comparison to one region (e.g. `#hero`),
  and `ignore_selectors` hide dynamic elements (cookie banners, live clocks) before
  capture without shifting layout. `wait_selector` lets SPAs finish rendering before capture (and fails with `read_timeout` if the selector never appears instead of comparing an incomplete page).
- When a visual change fires, a highlighted **pixel-diff overlay** (`.diff.png`) is generated so you can switch between the side-by-side slider and changed-pixel highlights. If
  the region disappears after a baseline exists, the change is reported as
  **watched region missing** (and "region restored" when it comes back) rather
  than failing every run; on the first check a selector that matches
  nothing is still an error, so a typo is visible immediately.
- The change detail shows the two compared runs as a **before/after slider**
  (`screenshots/<monitor_id>/<run_id>.png`) with the perceptual-hash summary in
  a collapsible panel, so you see the pixels that actually moved, not only the
  latest two screenshots. One detected change is enough: the baseline comes from
  the change's `previous_snapshot_id` run, falling back to the preceding
  succeeded run when the monitor detail page has only one change recorded.

### `security_scan`

Runs the URL through the **Cloudflare URL Scanner** on Cloudflare's edge and
watches the security verdict.

- Requires server-side credentials: `CLOUDFLARE_ACCOUNT_ID` and
  `CLOUDFLARE_URLSCANNER_TOKEN`. Without a token the check fails with a clear
  error (it never silently passes).
- Failures are surfaced with filterable error codes: `scan_not_configured`
  (no token), `scan_rejected` (the Scanner refused/aborted the target,
  status `failed`/`aborted`/`rejected`/`error`), `scan_task_error` (Cloudflare
  reported an unsuccessful scan, e.g. code 5021 "hostname was recently
  scanned"), `scan_error` (transient submit/result API or transport failure),
  and `read_timeout` (the scan did not finish in time).
- The digest is one fact per line, `malicious=`, `categories=`, `tags=`,
  `task.status=`, `task.apexDomain=`, `certificate=`, `server=`, `asn=`, and
  `tech=`, so the diff shows exactly which fact moved.
- Volatile counters (cookie counts, link counts, performance metrics) are
  deliberately excluded so an unchanged page does not alert on noise.
- `js_required` is rejected, the scan happens on Cloudflare's edge.
- Keep the interval **daily or slower**: each check is a real edge scan.

### `html_meta`

Watches the **code-level** facts that `page_content` deliberately ignores.

- Extracts `<title>`, `html lang`, a small allow-list of meta tags (description,
  robots, OpenGraph, Twitter cards, theme colour, etc.), canonical and hreflang
  links, schema.org `@type` values from JSON-LD, and external `<script src>`
  URLs.
- Each fact is one `key: value` line, diffed as an item set, so alerts read
  "meta robots removed" or "script src added" instead of a wall of HTML.
- Query strings and fragments are stripped from URLs so analytics tokens,
  cache-busting parameters and build ids do not cause false alerts. The one
  exception is the preview images (`og:image`, `twitter:image`): their query
  string is kept, because CDN resize/format params and signed-URL tokens
  change the image that is actually served, so a preview swap that only
  differs by query is a real change.
- Unlisted meta tags (CSRF tokens, build ids, arbitrary vendor tags) are
  ignored by design.
- Fetched over plain HTTP; `js_required` is rejected. Use it for SEO checks,
  tracking-script changes and compliance pages.
- Facts are bounded: at most 5 canonicals, 40 hreflang alternates, 20 JSON-LD
  types and 50 script URLs, with a total cap of 150 facts. The per-kind caps
  are applied before the total cap so a busy page cannot silently evict
  script or meta facts.

---

## Optional Context.dev provider (fetch failover)

Set `CONTEXT_DEV_API_KEY` in `backend/.env` (server-side only) to enable three
opt-in upgrades. With no key, every mode behaves exactly as documented above.

| Mode | Upgrade | Trigger |
| ---- | ------- | ------- |
| `product_price` | Structured price/currency from Context.dev `formats.product` instead of the first price-like regex match | Checks when the key is set **and** the monitor has no `css_selector` / `ignore_selectors`, `track_stock` is off, and no custom `POST`/headers are configured; falls back to local extraction on provider error |
| `site_links` | URL inventory from the Map URLs endpoint when no sitemap exists | Only after the normal sitemap discovery fails; a non-empty result replaces the `no_sitemap` error |
| `page_content` / `visual` | Markdown or screenshot capture from Context.dev | Only when local fetch/capture fails with `bot_challenge`, `http_error` (401/403/429), `read_timeout`, or a Playwright error **and** no custom `POST`/headers, `wait_selector`, `css_selector` scope (`page_content`), or `ignore_selectors` apply |

The provider is best-effort: failures never fail a check that would have worked
locally, and the original local error is preserved when the fallback also fails.
Each successful fallback spends Context.dev credits (1 per scrape / screenshot,
plus 1 when the product extraction succeeds), so keep schedules sane, a
hourly monitor is roughly 720 credits/month.

## Fetch reliability and previews

You can add any public `http(s)` URL as a monitor, but a monitor only produces a preview after a
**successful** check. The preview is a stored snapshot from that run, not a live view of the site.

- Public HTML, RSS/sitemap, README, JSON and price pages generally work over plain HTTP.
- JS-heavy pages need `js_required` (or `visual` mode) and a working local Playwright Chromium install.
- Bot protections (Cloudflare/ Turnstile challenges), login-only and paywalled pages can make a check
  fail with `bot_challenge` or `http_error`; no new preview is produced. Product Hunt is a common
  example. Enabling browser mode may help, but it does not bypass authentication.
- Private/loopback/link-local addresses are blocked by the SSRF guard on purpose, so `localhost`
  and LAN URLs cannot be monitored.
- The first successful run is a baseline; later successful runs create change events and update the
  preview.

If a check fails, open the monitor's run history to see the error code before debugging the preview.

## Creating monitors in the UI

The New monitor form has a **Use a starter template** picker with ten presets: Pricing page, Product price, Changelog, Job listings, API / JSON, Visual diff, HTML / meta, Docs page, Site links, and README. Choosing one sets the mode and a suggested check interval, and sets the name only when the name field is still empty. These are starting points; every field remains editable before you save.

The **From sitemap** tab on the same form discovers URLs from a site's sitemap and creates one monitor per selected URL. It offers seven modes: `page_content`, `site_links`, `product_price`, `list_items`, `json_field`, `visual`, and `html_meta`. The three excluded modes are `rss_feed`, `readme`, and `security_scan`. `rss_feed` needs a feed URL and `readme` needs a GitHub repository, neither of which is a page URL taken from a sitemap, so those monitors would fail on every check. `security_scan` is also left out of the import dropdown, though it stays available in the single URL create flow.

Both the New and Edit monitor forms expose a **Watch note** and a **Semantic alert condition** field under Advanced options. Use the watch note to record what you care about and to focus AI summaries. The semantic alert condition needs a configured LLM and filters out non-matching changes; when AI evaluation is unavailable or fails, the change is allowed through (fail open). These fields are where you put intent that a threshold alone cannot express.

## Choosing a mode

| If you want to watch... | Use |
| ----------------------- | --- |
| Any page's text | `page_content` |
| A pricing page | `product_price` |
| A JSON API's field | `json_field` |
| A blog index or changelog | `list_items` |
| A site's URL inventory | `site_links` |
| A feed | `rss_feed` |
| A repo's docs | `readme` |
| A layout or image change | `visual` |
| A site's security posture | `security_scan` |
| Code-level HTML/meta changes | `html_meta` |

## Related

- [docs/architecture.md](../architecture.md), where each mode is dispatched
- [docs/local-dev.md](../local-dev.md), running the workers each mode needs
