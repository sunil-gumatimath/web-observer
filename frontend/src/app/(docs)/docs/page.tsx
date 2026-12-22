import Link from "next/link";
import type { ReactNode } from "react";
import { Card, PageHeader } from "@/components/ui";

export const metadata = { title: "Documentation · Web Observer" };

const toc = [
  { id: "what-it-is", label: "What it is" },
  { id: "how-it-works", label: "How it works" },
  { id: "quick-start", label: "Quick start" },
  { id: "modes", label: "Monitor modes" },
  { id: "thresholds", label: "Alert thresholds" },
  { id: "create", label: "Create a monitor" },
  { id: "runs-changes", label: "Runs & changes" },
  { id: "alerts", label: "Alerts & channels" },
  { id: "share", label: "Share links" },
  { id: "settings", label: "Settings" },
  { id: "import", label: "Bulk import" },
  { id: "tips", label: "Tips & FAQ" },
];

function DocSection({
  id,
  title,
  children,
}: {
  id: string;
  title: string;
  children: ReactNode;
}) {
  return (
    <section id={id} className="scroll-mt-24">
      <h2 className="mb-3 text-xl font-semibold text-balance tracking-[-0.4px] text-[var(--ink)]">
        {title}
      </h2>
      <div className="space-y-3 text-sm leading-relaxed text-[var(--ink-muted)]">
        {children}
      </div>
    </section>
  );
}

function Step({ n, title, children }: { n: number; title: string; children: ReactNode }) {
  return (
    <li className="flex gap-3">
      <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-[var(--primary)]/10 text-xs font-bold text-[var(--primary)]">
        {n}
      </span>
      <div>
        <p className="font-medium text-[var(--fg)]">{title}</p>
        <p className="mt-0.5 text-[var(--ink-muted)]">{children}</p>
      </div>
    </li>
  );
}

export default function DocsPage() {
  return (
    <div>
      <PageHeader
        title="Documentation"
        description="How Web Observer works, and how to set up monitors, alerts, and imports."
      />

      <div className="grid gap-8 lg:grid-cols-[220px_1fr]">
        {/* TOC */}
        <aside className="hidden lg:block">
          <nav className="sticky top-24 space-y-1" aria-label="On this page">
            <p className="section-label mb-3">On this page</p>
            {toc.map((item) => (
              <a
                key={item.id}
                href={`#${item.id}`}
                className="block rounded-[8px] px-2.5 py-1.5 text-sm text-[var(--ink-subtle)] transition hover:bg-[var(--surface-2)] hover:text-[var(--ink)]"
              >
                {item.label}
              </a>
            ))}
          </nav>
        </aside>

        <div className="min-w-0 space-y-10">
          {/* Mobile TOC */}
          <Card className="!py-4 lg:hidden">
            <p className="section-label mb-2">On this page</p>
            <div className="flex flex-wrap gap-2">
              {toc.map((item) => (
                <a
                  key={item.id}
                  href={`#${item.id}`}
                  className="rounded-full border border-[var(--hairline)] px-2.5 py-1 text-xs text-[var(--ink-subtle)] hover:border-[var(--hairline-strong)] hover:text-[var(--ink)]"
                >
                  {item.label}
                </a>
              ))}
            </div>
          </Card>

          <DocSection id="what-it-is" title="What it is">
            <p>
              <strong className="text-[var(--fg)]">Web Observer</strong> watches
              public web pages (or parts of them) on a schedule. When content changes, it stores a
              clear before/after diff and can notify you by email, Slack, or Discord.
            </p>
            <p>Use it for pricing pages, changelogs, competitor sites, docs, APIs, or any URL you care about.</p>
            <Card className="!p-4 !shadow-none">
              <p className="text-sm text-[var(--ink-muted)]">
                <span className="font-medium text-[var(--primary)]">Not uptime monitoring.</span>{" "}
                This app focuses on <em>content change</em> (what changed on the page), not whether the
                server is merely online.
              </p>
            </Card>
          </DocSection>

          <DocSection id="how-it-works" title="How it works">
            <ol className="space-y-4">
              <Step n={1} title="You create a monitor">
                Pick a URL, a mode (page content, site links, product price, list
                items, JSON field, RSS feed, GitHub README, visual diff,
                security scan, or HTML / meta), and how often to check.
              </Step>
              <Step n={2} title="A worker fetches the page">
                The backend pulls the page (HTTP or Playwright if JavaScript is required) and
                extracts the content you care about.
              </Step>
              <Step n={3} title="First success = baseline">
                The first successful run saves a content hash as the baseline.{" "}
                <strong className="text-[var(--fg)]">No alert is sent</strong> for
                the baseline.
              </Step>
              <Step n={4} title="Later runs compare hashes">
                If the hash differs, a change event is saved with a deterministic diff (and optional
                AI summary). Alerts go to your channels.
              </Step>
            </ol>
          </DocSection>

          <DocSection id="quick-start" title="Quick start">
            <ol className="list-decimal space-y-2 pl-5">
              <li>
                <Link href="/sign-in" className="text-[var(--primary)] hover:opacity-80">
                  Sign in with GitHub
                </Link>
                .
              </li>
              <li>
                Open{" "}
                <Link href="/monitors/new" className="text-[var(--primary)] hover:opacity-80">
                  New monitor
                </Link>
                , enter a name and public HTTPS URL.
              </li>
              <li>Choose a mode (start with <strong>Page content (main page text)</strong> if unsure).</li>
              <li>Set check interval (minimum 15 minutes) and optional alert email.</li>
              <li>
                Open the monitor and click <strong>Run now</strong> to take a baseline immediately
                (scheduled checks need the worker + scheduler running).
              </li>
              <li>
                After a real change on the site, run again — you should see a change event and an
                alert if channels are configured.
              </li>
            </ol>
            <p className="pt-1">
              Also add channels under{" "}
              <Link href="/settings" className="text-[var(--primary)] hover:opacity-80">
                Settings
              </Link>{" "}
              so alerts have somewhere to go.
            </p>
          </DocSection>

          <DocSection id="modes" title="Monitor modes">
            <div className="overflow-x-auto rounded-lg border border-[var(--hairline)]">
              <table className="w-full text-left text-sm">
                <thead>
                  <tr className="border-b border-[var(--hairline)] bg-[var(--surface-1)]">
                    <th className="px-3 py-2.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--ink-subtle)]">
                      Monitor
                    </th>
                    <th className="px-3 py-2.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--ink-subtle)]">
                      What it watches
                    </th>
                    <th className="px-3 py-2.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--ink-subtle)]">
                      Alerts on
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--hairline)]">
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      Site links
                    </td>
                    <td className="px-3 py-3">The site&apos;s sitemap</td>
                    <td className="px-3 py-3">New links, removed links, or both</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      Page content
                    </td>
                    <td className="px-3 py-3">
                      A single page, optional CSS selector section, or plain-text file (such as <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">robots.txt</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">llms.txt</code>, Markdown, CSV, or YAML)
                    </td>
                    <td className="px-3 py-3">Any content change, with a line-level diff</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      Product price
                    </td>
                    <td className="px-3 py-3">A product page</td>
                    <td className="px-3 py-3">Price or currency changes (checks every 24h by default)</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      List items
                    </td>
                    <td className="px-3 py-3">A CSS-selector link list on a page</td>
                    <td className="px-3 py-3">Added or removed items as clickable links</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      RSS feed
                    </td>
                    <td className="px-3 py-3">An RSS/Atom feed URL, read over plain HTTP</td>
                    <td className="px-3 py-3">Added or removed entries (matched on GUID/link)</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      GitHub README
                    </td>
                    <td className="px-3 py-3">A repo&apos;s README.md on its default branch (or targeting a branch via <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">/tree/&lt;branch&gt;</code>; falls back to <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">main</code>/<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">master</code> if that branch has no README) — enter <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">owner/repo</code> or the full GitHub URL</td>
                    <td className="px-3 py-3">Documentation changes, with a markdown diff</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      JSON field
                    </td>
                    <td className="px-3 py-3">A single value or wildcard list (<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">$.items[*].price</code>) in a GET/POST JSON endpoint, addressed in <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">css_selector</code></td>
                    <td className="px-3 py-3">Value changes at that path</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      Visual diff
                    </td>
                    <td className="px-3 py-3">A page rendered in a real browser, compared by screenshot</td>
                    <td className="px-3 py-3">Visible changes between screenshots</td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      Security scan
                    </td>
                    <td className="px-3 py-3">
                      A URL scanned on Cloudflare&apos;s edge (needs a URL Scanner
                      token on the server)
                    </td>
                    <td className="px-3 py-3">
                      Verdict, category, certificate and technology-stack changes
                    </td>
                  </tr>
                  <tr>
                    <td className="px-3 py-3 font-medium text-[var(--fg)]">
                      HTML / meta
                    </td>
                    <td className="px-3 py-3">
                      Title, allow-listed meta tags, canonical/alternate links,
                      JSON-LD types, and external script URLs over plain HTTP
                    </td>
                    <td className="px-3 py-3">
                      Added or removed code-level HTML/meta facts
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p>
              <strong className="text-[var(--fg)]">JavaScript rendering &amp; wait selector</strong> —
              enable Playwright when the page only shows content after client-side render, and optionally set{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">wait_selector</code>{" "}
              so Playwright waits for dynamic DOM nodes before scraping or screenshotting (the element picker also offers an on-demand JavaScript preview toggle for SPAs).
              Site links, RSS feed, GitHub README, security scan, and HTML / meta always fetch over
              plain HTTP (<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">js_required</code> is rejected for those modes); the other modes can use Playwright when
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">js_required</code> is enabled.
            </p>
            <p>
              <strong className="text-[var(--fg)]">Ignore selectors &amp; visual masks</strong> — for
              page content, list items, product price, and visual monitors, list CSS selectors (one per line) to strip cookie banners,
              ads, or volatile regions (in visual mode, matching regions are hidden cleanly before screenshotting without collapsing layout, and visual change alerts include a highlighted pixel-diff overlay). List items and page content also support their own{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">css_selector</code>{" "}
              to scope what is watched.
            </p>
          </DocSection>

          <DocSection id="thresholds" title="Alert thresholds">
            <p>
              Each monitor can set per-mode <strong className="text-[var(--fg)]">alert thresholds</strong> (stored as <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">alert_config</code>) in the New and Edit monitor forms.
              Leave every field empty to alert on <strong className="text-[var(--fg)]">any change</strong>.
              A change that does not meet its thresholds is kept as <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">is_noise=true</code> with a reason — stored and viewable, but excluded from notifications and digests.
            </p>
            <ul className="list-disc space-y-1.5 pl-5">
              <li>
                <strong className="text-[var(--fg)]">Product price</strong> — <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">track_stock</code> (detect In stock / Out of stock / Pre-order status alongside price), <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">price_below</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">price_above</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">percent_change</code> (minimum % move).
              </li>
              <li>
                <strong className="text-[var(--fg)]">JSON field</strong> — <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">value_below</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">value_above</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">percent_change</code> (minimum % move of the numeric value). <strong className="text-[var(--fg)]">Page content</strong> uses <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">percent_change</code> for the minimum share of edited characters in the longer snapshot.
              </li>
              <li>
                <strong className="text-[var(--fg)]">List items / site links / RSS feed / HTML / meta</strong> — <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">list_min_added</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">list_min_removed</code> (minimum added/removed items).
              </li>
              <li>
                <strong className="text-[var(--fg)]">Security scan</strong> — <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">list_min_added</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">list_min_removed</code> (minimum changed facts).
              </li>
              <li>
                <strong className="text-[var(--fg)]">All modes</strong> — <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">min_diff_chars</code> (minimum changed characters; for <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">visual</code> mode this sets the perceptual-hash distance threshold, where larger means fewer alerts), <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">keyword_must_include</code> / <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">keyword_must_exclude</code> (plain comma-separated phrase filters, case-insensitive) and <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">regex_must_match</code> / <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">regex_must_not_match</code> (not used for <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">visual</code>), <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">cooldown_minutes</code> (quiet period after an alert), <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">flap_window_minutes</code> + <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">flap_max_alerts</code> (bundle alerts when a monitor flaps).
              </li>
            </ul>
          </DocSection>

          <DocSection id="create" title="Create a monitor">
            <p>
              Go to{" "}
              <Link href="/monitors/new" className="text-[var(--primary)] hover:opacity-80">
                New monitor
              </Link>
              .
            </p>
            <ul className="list-disc space-y-1.5 pl-5">
              <li>
                <strong className="text-[var(--fg)]">Name</strong> — label in the UI
                (e.g. “Competitor pricing”).
              </li>
              <li>
                <strong className="text-[var(--fg)]">URL</strong> — must be a public{" "}
                <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">
                  http://
                </code>{" "}
                or{" "}
                <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">
                  https://
                </code>{" "}
                address the server can reach (private/internal IPs are blocked for safety).
              </li>
              <li>
                <strong className="text-[var(--fg)]">Interval</strong> — minutes
                between scheduled checks (minimum 15 by default; business and
                enterprise plan tiers define a 5-minute floor when server config permits).
              </li>
              <li>
                <strong className="text-[var(--fg)]">Alert email</strong> — optional. Adding one
                creates a workspace email channel (admins and owners only), and every enabled
                workspace channel receives alerts for all monitors; there is no per-monitor
                channel override.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Mode-specific input</strong> — list items needs a CSS selector; JSON field needs a JSON path (e.g. <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">$.data.price</code>); GitHub README accepts <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">owner/repo</code> or the full GitHub URL; RSS feed takes the feed URL.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Alert thresholds</strong> — optional per-mode limits (see <a href="#thresholds" className="text-[var(--primary)] hover:opacity-80">Alert thresholds</a>); blank means alert on any change. Editable in the New and Edit monitor forms.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Semantic alert condition</strong> — optional
                plain-English rule (e.g. “Alert only if pricing changes or a new tier is added”).
                Changes not satisfying this condition are automatically triaged as noise to prevent notification fatigue.
              </li>
            </ul>
            <p>
              After create, open the monitor detail page to <strong>Run now</strong>,{" "}
              <strong>Pause</strong> / <strong>Resume</strong>, <strong>Edit</strong>, or{" "}
              <strong>Delete</strong>.
            </p>
            <p className="rounded-lg border border-[var(--warning)]/25 bg-[var(--warning)]/10 px-3 py-2 text-[var(--ink)]">
              Editing URL, mode, or selector creates a <strong>new baseline</strong> on the next
              success (no alert for that re-baseline).
            </p>
          </DocSection>

          <DocSection id="runs-changes" title="Runs & changes">
            <p>
              On each monitor detail page you will see:
            </p>
            <ul className="list-disc space-y-1.5 pl-5">
              <li>
                <strong className="text-[var(--fg)]">Recent runs</strong> — status
                (succeeded / failed), HTTP code, latency, and errors.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Changes</strong> — events where
                content differed from the previous hash. Open one for the full diff.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Text diffs</strong> — GitHub-style added/removed line views (split + unified) for every content change via <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">GithubDiff</code> + <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">unifiedDiff</code>.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Opt-in screenshots</strong> — when <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">screenshots_enabled</code> is on for non-visual monitors, browser runs and signal changes capture an advisory Playwright screenshot (<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">screenshots/{"{monitor_id}/{change.run_id}.png"}</code>) asynchronously off the critical path — off by default to avoid forcing Playwright on text monitors. By contrast, <strong>Visual diff</strong> mode captures and hashes (pHash) the screenshot synchronously during the check before the run can complete.
              </li>
              <li>
                <strong className="text-[var(--fg)]">AI change summaries & impact</strong> — plain-language titles, summaries, impact rating (<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">critical</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">high</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">medium</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">low</code>), and model confidence scores stored per change.
              </li>
              <li>
                <strong className="text-[var(--fg)]">AI semantic triage</strong> — optional per-monitor <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">semantic_trigger</code> and <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">watch_note</code>; non-matching changes are held as <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">is_noise=true</code> in the dashboard, excluded from alerts, and fail-open on LLM error.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Brand-aware dashboard</strong> — adding a website auto-fills logo/title/description/hero from HTML <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">og:*</code> meta and re-hosts via <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">brand-assets/</code> for dashboard + public share pages (no Context.dev).
              </li>
            </ul>
            <p>
              On a change detail page you can mark something as <strong>noise</strong> (false alarm)
              so you can filter signal later. Diffs are deterministic text comparisons of the
              extracted content. Nothing is deleted — held noise is still stored and viewable, just not delivered.
            </p>
          </DocSection>

          <DocSection id="alerts" title="Alerts & channels">
            <p>
              <strong className="text-[var(--fg)]">Alerts inbox</strong> — every change is stored in-app with <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">is_read</code>/<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">is_noise</code> state, independent of external notifications. Filter Signal / Unread / Noise at <Link href="/alerts" className="text-[var(--primary)] hover:opacity-80">Alerts</Link>.
            </p>
            <p>
              Configure channels under{" "}
              <Link href="/settings" className="text-[var(--primary)] hover:opacity-80">
                Settings → Notifications
              </Link>
              :
            </p>
            <ul className="list-disc space-y-1.5 pl-5">
              <li>
                <strong className="text-[var(--fg)]">Email</strong> — uses Resend
                when the API key is configured on the server (or per-workspace override).
              </li>
              <li>
                <strong className="text-[var(--fg)]">Slack</strong> — paste an
                incoming webhook URL.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Discord</strong> — paste a
                Discord webhook URL.
              </li>
            </ul>
            <p>
              Enable only the channels you want. Alerts fire when a non-baseline content change is
              detected (and the notifications worker is running). Noise-marked changes do not notify.
              Each channel has a <strong className="text-[var(--fg)]">Send test</strong> button so you can verify delivery before a real change arrives.
            </p>
            <p>
              Optional <strong>digests</strong> (daily / weekly) summarize activity with an <strong>AI Executive Briefing</strong> instead of only
              real-time pings — set cadence and UTC hour in Settings → Preferences. The hour preference is a <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">digest_hour_utc</code> hour-of-day (UTC), so a daily digest arrives at the same UTC time each day.
            </p>
          </DocSection>

          <DocSection id="share" title="Share links">
            <p>
              Generate a read-only public page per monitor (<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">/share/{"{token}"}</code> — unguessable, hashed at rest, no login required).
              The public page is <strong className="text-[var(--fg)]">summaries only</strong>: it shows change summaries, never screenshots (screenshot comparison stays inside the app). The monitor&apos;s <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">watch_note</code> is shown (“Watching: …”) so viewers know what is being watched.
            </p>
          </DocSection>

          <DocSection id="settings" title="Settings">
            <ul className="list-disc space-y-1.5 pl-5">
              <li>
                <strong className="text-[var(--fg)]">Preferences</strong> — digest cadence and
                hour (UTC) plus AI summaries (heuristic if no LLM key is set; toggle <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">ai_summaries_enabled</code>).
              </li>
              <li>
                <strong className="text-[var(--fg)]">AI and email providers</strong> — run managed (the server provides <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">LLM_API_KEY</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">LLM_API_BASE</code>, <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">LLM_MODEL</code> and <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">RESEND_API_KEY</code>) or let each workspace bring its own keys here (workspace keys override the global ones). One OpenAI-compatible provider is supported out of the box: <strong className="text-[var(--fg)]">Kilo Gateway</strong> (the default, with free models). Any other OpenAI-compatible base URL works too via <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">LLM_API_BASE</code>.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Notifications</strong> — the workspace&apos;s
                email, Slack and Discord channels, each with a{" "}
                <strong className="text-[var(--fg)]">Send test</strong> button.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Team access</strong> — invite members with expiring multi-use links (<code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">/invite/{"{token}"}</code>) and manage existing members&apos; roles. The workspace switcher lives in the app header.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Integrations</strong> — optional automation hooks for external tools: <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">mtw_*</code> API keys and signed webhooks with <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">X-MTW-Signature</code>.
              </li>
              <li>
                <strong className="text-[var(--fg)]">Advanced</strong> — API base URL and health,
                the active auth mode, and (in internal-token dev mode) the workspace ID editor.
              </li>
            </ul>
            <p>
              Public share links are created on the monitor detail page, not in Settings — see{" "}
              <a href="#share" className="text-[var(--primary)] hover:opacity-80">Share links</a>.
            </p>
          </DocSection>

          <DocSection id="import" title="Bulk import">
            <p>
              Use{" "}
              <Link href="/import" className="text-[var(--primary)] hover:opacity-80">
                Import
              </Link>{" "}
              to create many monitors from CSV or JSON. Expected CSV columns:
            </p>
            <pre className="overflow-x-auto rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] p-3 font-mono text-xs text-[var(--ink-muted)]">
              {`name,url,mode,schedule_interval_minutes
Example,https://example.com/,page_content,60
Pricing,https://example.com/pricing,product_price,1440
Links,https://example.com/blog,list_items,60`}
            </pre>
            <p>
              Valid modes:{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">page_content</code>
              ,{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">site_links</code>
              ,{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">product_price</code>
              ,{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">list_items</code>{" "}
              (requires <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">css_selector</code>
              ),{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">json_field</code>{" "}
              (requires a JSON path in{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">css_selector</code>, e.g.{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">$.data.price</code>
              ),{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">rss_feed</code>
              ,{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">readme</code>{" "}
              (a GitHub repository, e.g.{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">owner/repo</code>
              ),{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">visual</code>
              ,{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">security_scan</code>, and{" "}
              <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">html_meta</code>.
            </p>
          </DocSection>

          <DocSection id="tips" title="Tips & FAQ">
            <div className="space-y-4">
              <div>
                <p className="font-medium text-[var(--fg)]">
                  Why didn’t I get an email on the first run?
                </p>
                <p>
                  First success only sets the baseline. Alerts start on later changes. Also confirm
                  the notifications worker is running and Resend / channel addresses are correct.
                </p>
              </div>
              <div>
                <p className="font-medium text-[var(--fg)]">
                  Schedule isn’t running by itself
                </p>
                <p>
                  Scheduled checks require the scheduler process alongside the API, Redis, and the
                  Dramatiq workers (
                  <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">http_checks</code>
                  ,{" "}
                  <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">browser_checks</code>
                  ,{" "}
                  <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">notifications</code>
                  , and{" "}
                  <code className="rounded bg-[var(--surface-2)] px-1 py-0.5 text-xs text-[var(--ink)] border border-[var(--hairline)]">ai_enrichment</code>
                  {" "}when async AI enrichment is enabled). “Run now” only needs the API, workers, and Redis.
                </p>
              </div>
              <div>
                <p className="font-medium text-[var(--fg)]">Too many false alerts</p>
                <p>
                  Prefer CSS selector over whole page, add ignore selectors for banners/ads, or
                  mark noisy changes as noise. Narrower extraction = cleaner signal.
                </p>
              </div>
              <div>
                <p className="font-medium text-[var(--fg)]">
                  Overview usage numbers
                </p>
                <p>
                  The dashboard shows monitors count, checks today, and notifications today against
                  your plan limits.
                </p>
              </div>
            </div>

            <Card className="!p-4 mt-4">
              <p className="text-sm text-[var(--ink-muted)]">
                Need to create a monitor now?{" "}
                <Link
                  href="/monitors/new"
                  className="font-medium text-[var(--primary)] hover:opacity-80"
                >
                  New monitor →
                </Link>
              </p>
            </Card>
          </DocSection>
        </div>
      </div>
    </div>
  );
}
