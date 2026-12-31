<p align="center">
  <img src="assets/web-observer.svg" alt="Web Observer logo" width="320" />
</p>

# Web Observer

> Tell me when the web pages I care about change, and clearly explain what changed.

Web Observer is a web change-detection and alerting platform. You create a monitor; workers check it on a schedule, hash what they see, and notify you only when a change matters.

[Architecture](#architecture) · [Get started](#get-started) · [Documentation](docs/)

## Highlights

- **10 monitoring modes:** page content (including `js_required` SPAs), sitemaps, RSS/Atom, GitHub READMEs, prices, CSS-selector lists, JSON values, visual screenshots, Cloudflare security scans, and HTML/meta facts.
- **Signal, not spam:** content-hash and perceptual-image diffs, conditional thresholds, watch-note AI triage, noise marking, adaptive intervals, and an alerts inbox.
- **Reliable delivery:** email (Resend), Slack, Discord, HMAC-signed webhooks, and in-app alerts, driven by an outbox with bounded retries.
- **Runs anywhere:** local processes against hosted Neon Postgres and local Redis, with opt-in $0 Cloudflare edge features for share-page caching, R2 snapshots, and URL Scanner security verdicts.
- **Built for teams:** workspaces, RBAC, audit log, API keys, invite links, public share pages, and per-workspace BYO keys.

> **Status:** Phases 0 through 7 complete. Post-roadmap work added the alerts inbox, conditional thresholds (including stock tracking and keyword filters), AI triage, Redis dedup caching, tags, run-log exports, brand enrichment, encrypted webhook secrets and HTTP request headers, JS selector previews, `wait_selector`, visual masks with `.diff.png` highlight overlays, and per-principal rate limits. Schema head: Alembic `035_brand_jsonb_snapshot_ws_idx`. Test counts change as fixes land, so [CI](.github/workflows/ci.yml) is the source of truth.

## Architecture

One idea: **you watch pages, workers do the checking, and you get told only when something matters.**

Stack: **Next.js** (App Router, React 19, GitHub OAuth, Tailwind) → **FastAPI** → **Neon Postgres** + **Redis** (Dramatiq broker) → **Dramatiq workers** (HTTP / Playwright / notifications) → alert channels. Snapshots go to local disk or S3-compatible storage; Alembic owns the schema.

### At a glance (10-second view)

In brief: who talks to what. The component map below expands it.

```mermaid
flowchart LR
    YOU["You / team"]
    UI["Next.js UI<br/>:3000 · GitHub OAuth"]
    API["FastAPI<br/>:8002 · REST + SSE"]
    PG[("Neon Postgres")]
    RD[("Redis queues")]
    SCHED["Scheduler"]
    W["Dramatiq workers<br/>HTTP · Playwright · AI · notify"]
    SRC["Monitored pages"]
    ST["Snapshots<br/>disk or S3/R2"]
    OUT["Resend · Slack · Discord<br/>signed webhooks · inbox"]
    AUTH["GitHub OAuth · Session Cookie"]
    EDGE["Cloudflare edge<br/>share cache · URL Scanner"]

    YOU --> UI
    UI -->|REST + SSE| API
    API <--> AUTH
    API <--> PG
    API --> RD
    SCHED -->|claim due monitors| PG
    SCHED -->|enqueue checks| RD
    RD --> W
    W <--> PG
    W --> ST
    W --> SRC
    W --> OUT
    UI -.->|/share/| EDGE
    W -.->|opt-in| EDGE
    EDGE -.-> SRC
```

### Component map

```mermaid
flowchart TB
    subgraph Browser["Browser"]
        UI["Next.js UI · :3000<br/>GitHub OAuth · live SSE · visual diff viewer"]
    end

    subgraph Procs["Local processes"]
        API["FastAPI · :8002<br/>REST /api/v1 · SSE streams · /metrics"]
        SCHED["Scheduler<br/>claims due monitors<br/>60s lease + stuck-run reaper"]
        WHTTP["HTTP check worker<br/>http_checks queue"]
        WBROWSER["Browser check worker<br/>Playwright subprocess<br/>browser_checks queue"]
        WNOTIFY["Notification workers<br/>notifications queue"]
        JOBS["Digest + Retention jobs<br/>standalone loops (optional)"]
    end

    subgraph Stores["Data stores"]
        PG[("Neon Postgres<br/>monitors · runs · snapshots · changes")]
        RD[("Redis<br/>queues · rate limits · SSE wakeup hints")]
        ST[("Snapshots<br/>./data/snapshots or S3/R2")]
    end

    subgraph Edge["Cloudflare edge: opt-in, free tier"]
        SCS["share-cache worker<br/>caches /share/ on the app hostname (routes + CACHE_HOST)"]
        SCAN["URL Scanner<br/>security_scan verdicts"]
    end

    TARGET["Monitored web pages"]
    CHANNELS["Resend · Slack · Discord"]
    GITHUB["GitHub OAuth 2.0"]

    UI -->|"REST + SSE"| API
    API <--> GITHUB
    API <--> PG
    API -->|"manual run / import"| RD
    SCHED <--> PG
    SCHED -->|"enqueue checks"| RD
    RD --> WHTTP
    RD --> WBROWSER
    RD --> WNOTIFY
    WHTTP <--> PG
    WBROWSER <--> PG
    WNOTIFY <--> PG
    WHTTP --> ST
    WBROWSER --> ST
    WHTTP --> TARGET
    WBROWSER --> TARGET
    WHTTP -->|"security_scan mode"| SCAN
    WNOTIFY --> CHANNELS
    JOBS <--> PG
    JOBS --> CHANNELS
    UI -.->|"/share/ pages"| SCS
```

The full module diagram, ERD, and manual-run sequences live in [docs/architecture.md](docs/architecture.md).

### A check from start to finish

```mermaid
sequenceDiagram
    actor You
    participant UI as Next.js UI
    participant API as FastAPI
    participant DB as Neon Postgres
    participant S as Scheduler
    participant Q as Redis queue
    participant W as Check workers
    participant P as Target page
    participant N as Notify channels

    You->>UI: Create monitor (URL + mode)
    UI->>API: POST /monitors
    API->>DB: Save monitor + queue immediate first check
    loop Every minute
        S->>DB: Claim due monitors (FOR UPDATE SKIP LOCKED, 60s lease)
        S->>Q: Enqueue check jobs
    end
    Q->>W: Run check (HTTP or Playwright)
    W->>P: Fetch page
    P-->>W: Content
    W->>DB: Hash + snapshot + compare to previous run
    alt First success
        W->>DB: Save baseline (no alert)
    else Unchanged (hash or visual pHash)
        W-->>UI: Quiet, adaptive interval may stretch
    else Changed
        W->>DB: Save diff + AI summary (thresholds + noise triage applied)
        W->>Q: Enqueue notifications
        Q->>W: Deliver
        W-->>N: Email · Slack · Discord · signed webhook
    end
    W-->>UI: SSE live update on the monitor detail page
```

### What happens on a change

```mermaid
flowchart LR
    A["Fetch"] --> B{"HTTP error or<br/>empty extraction?"}
    B -->|yes| FAIL["Run failed<br/>logged; failure alert after N"]
    B -->|no| C["Hash content"]
    C --> D{"First success?"}
    D -->|yes| BASE["Baseline, no alert"]
    D -->|no| E{"Hash / visual pHash<br/>same as previous?"}
    E -->|yes| SAME["Unchanged, no alert"]
    E -->|no| F{"Conditional thresholds +<br/>watch-note AI triage"}
    F -->|"noise or below threshold"| NOISE["Held in Alerts inbox<br/>is_noise=true · no notify"]
    F -->|signal| CHANGE["Change event<br/>diff + AI summary<br/>+ screenshot if enabled"]
    CHANGE --> G["Notify channels ·<br/>signed webhooks · inbox"]
```

<details>
<summary><strong>Under the hood (for contributors)</strong></summary>

- Workers are Python `dramatiq` on four queues via `RedisBroker`: `http_checks`, `browser_checks`, `notifications`, `ai_enrichment`. Alerts fan out from `NotificationOutbox` / `WebhookDelivery` rows with at-least-once sends (`max_retries=5`), atomic claiming, and stale-retry reapers.
- Due-monitor claiming is Postgres-driven (`FOR UPDATE SKIP LOCKED`, 60s lease + jitter), so schedulers never double-claim. `run_reaper` recovers stuck runs, and terminal writes are fenced (`UPDATE ... WHERE status = 'running'`) so no reaper or late exception can overwrite a committed run state.
- Snapshots store raw HTML + normalized text with a SHA256 `content_hash`; visual mode uses 2D DCT pHash (256 bits, threshold 8). Change rows carry `is_noise` / `is_read`; webhooks are HMAC-signed with encrypted secrets.
- Rate limits use Redis counters per verified principal (or IP), failing open to in-memory counters when Redis is down; `domain_guard` likewise fails open on Redis outages so transient Redis errors cannot turn checks into terminal failures. Regex rules run under a 50 ms timeout; CSS selectors (300 chars) and URLs (2048 chars) are capped at the schema and bulk-import layers.
- An external LLM is called only when `LLM_API_KEY` is set; otherwise summaries/triage use local heuristics. Committed succeeded browser runs queue advisory screenshot captures (`screenshots/{monitor_id}/{run_id}.png`) off the critical path, and `/metrics` is rate limited to 30/min.
- The SSRF guard (`backend/app/security/ssrf.py`) blocks private/loopback/link-local/metadata IPs and credentialed URLs, re-validates redirects, and tries every validated IP so one dead CDN PoP can't fail a check.

Full diagrams: [docs/architecture.md](docs/architecture.md).

</details>

## Documentation

| Doc | Topic |
| --- | --- |
| [docs/](docs/) | Documentation index |
| [docs/local-dev.md](docs/local-dev.md) | Run locally + operations reference (processes, secrets, retention) |
| [docs/architecture.md](docs/architecture.md) | Deep architecture: modules, ERD, manual-run + pipeline sequences |
| [docs/auth-modes.md](docs/auth-modes.md) | Auth modes (dev token / GitHub OAuth / API keys) |
| [docs/guides/github-oauth.md](docs/guides/github-oauth.md) | GitHub OAuth setup and security notes |
| [docs/guides/cloudflare-free-features.md](docs/guides/cloudflare-free-features.md) | Cloudflare free tier end-to-end |
| [docs/guides/monitoring-modes.md](docs/guides/monitoring-modes.md) | The 10 monitoring modes, options, and limits |
| [docs/security/threat-model.md](docs/security/threat-model.md) | Security policy: SSRF, tenant isolation, out of scope |

Alongside the Markdown docs, the app serves in-app documentation at `/docs` (source: `frontend/src/app/(docs)/docs/page.tsx`).

## Get started

### Prerequisites

| Piece | This project |
| --- | --- |
| Database | **Neon** Postgres (or local Postgres): `DATABASE_URL` in `backend/.env` |
| Queue | **Redis** on `localhost:6379` |
| Auth | **GitHub OAuth:** `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` in `backend/.env` |
| Email | **Resend**, optional for alerts |
| Snapshots | Local disk (`STORAGE_BACKEND=local`) or S3-compatible storage |
| Toolchain | Python 3.12+, Node.js 22, Playwright Chromium for JS rendering / screenshots |

### 1. Configure environment

Secrets live in gitignored env files. Never commit them.

`backend/.env` (minimum):

```env
APP_ENV=development
DATABASE_URL=postgresql+psycopg://USER:PASS@HOST/neondb?sslmode=require
REDIS_URL=redis://localhost:6379/0
STORAGE_BACKEND=local
INTERNAL_API_TOKEN=dev-internal-token
SECRET_KEY=change-me-in-production
GITHUB_CLIENT_ID=<your-github-oauth-client-id>
GITHUB_CLIENT_SECRET=<your-github-oauth-client-secret>
FRONTEND_URL=http://localhost:3000
```

- `APP_ENV` is not optional: an unset value is treated as non-development, so the production guards stay active.
- Use `postgresql+psycopg://`, not plain `postgresql://`.
- Pin `SECRET_KEY` / `INTERNAL_API_TOKEN` in production. A random restart value makes stored workspace keys unreadable and invalidates every `mtw_` API key.
- In production (`APP_ENV=production`) the API refuses placeholder secrets and skips `create_all`; schema comes only from Alembic: `cd backend && alembic upgrade head`.

Full backend variable list: [.env.example](.env.example).

`frontend/.env.local`:

```env
NEXT_PUBLIC_API_BASE_URL=
API_PROXY_TARGET=http://127.0.0.1:8002
NEXT_PUBLIC_INTERNAL_API_TOKEN=dev-internal-token
# Optional: NEXT_PUBLIC_DEV_WORKSPACE_ID=
# Optional: NEXT_PUBLIC_CF_BEACON_TOKEN=
# Optional: NEXT_PUBLIC_SCREENSHOT_CDN_URL=https://screenshots.example.com
```

`NEXT_PUBLIC_API_BASE_URL` must match the API port you start. Full frontend list: [frontend/.env.example](frontend/.env.example).

### 2. Install (one time)

Linux / macOS:

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock
python -m playwright install chromium   # JS rendering / screenshots
cd ../frontend && npm ci
```

Windows (PowerShell):

```powershell
cd backend
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install --require-hashes -r requirements-dev.lock
python -m playwright install chromium
cd ..\frontend; npm ci
```

`npm ci` is CI-canonical. Python 3.12+ and Node.js 22.

### 3. Run the stack

Redis must be running. Start these processes from `backend/` (the frontend one from `frontend/`):

| # | Process | Command |
| --- | --- | --- |
| 1 | API | `uvicorn app.main:app --host 127.0.0.1 --port 8002` |
| 2 | HTTP + notification worker | `dramatiq app.workers --queues http_checks notifications --processes 1 --threads 2` |
| 2b | AI enrichment worker | `dramatiq app.workers --queues ai_enrichment --processes 1 --threads 1` |
| 3 | Browser worker | `dramatiq app.workers --queues browser_checks --processes 1 --threads 1` |
| 4 | Scheduler | `python -m app.scheduler` |
| 5 | Frontend | `npm run dev` (port 3000) |

The browser worker is required for `js_required` monitors and opt-in screenshots. Use `--threads 1` on Windows; Playwright runs in a subprocess to avoid `[Errno 9] Bad file descriptor`.

Optional jobs for manual/non-Docker runs: `python -m app.digest_job --loop` (daily/weekly digests) and `python -m app.retention_job [--loop]` (purge old snapshots/runs).

Docker alternative: one container with everything inside (includes `digest` and `retention` loops via `docker/supervisord.conf`). `./scripts/docker-up.sh` exports `NEXT_PUBLIC_*` build args from `frontend/.env.local` (excluding `NEXT_PUBLIC_INTERNAL_API_TOKEN`) and warns if `GITHUB_CLIENT_ID` is unset in `backend/.env`, since the image builds Next.js with `NODE_ENV=production` and requires GitHub OAuth for signed-in routes:

```bash
./scripts/docker-up.sh              # build + start (API :8002, frontend :3000, workers, scheduler, digest, retention, redis)
./scripts/docker-up.sh down         # stop
./scripts/docker-up.sh logs -f      # follow logs
./scripts/docker-up.sh ps           # container status
```

| URL | What |
| --- | --- |
| <http://127.0.0.1:3000> | UI |
| <http://127.0.0.1:8002/docs> | API docs |
| <http://127.0.0.1:8002/health> | API up? |
| <http://127.0.0.1:8002/ready> | DB reachable? |
| <http://127.0.0.1:8002/metrics> | Prometheus metrics |

"Failed to fetch" in the UI means the API is down or `NEXT_PUBLIC_API_BASE_URL` does not match its port.

### 4. First check

1. Open <http://127.0.0.1:3000> → **Sign in with GitHub**.
2. **Settings → Alert channels** → add your email (optional).
3. **New monitor** → e.g. `https://example.com/` (enable screenshots for image history).
4. Open the monitor → **Run now**. The first success is the baseline, so no alert fires.

## Features

A short tour of what the platform does. Expand the reference for the full detail.

<details>
<summary><strong>Full feature reference</strong></summary>

### Monitoring modes

`page_content` (main content, optional CSS selector scoping, plain-text files verbatim, `js_required` + `wait_selector` for SPAs) · `site_links` (sitemap URL set) · `rss_feed` (RSS/Atom entries) · `readme` (GitHub README via `owner/repo` or URL, GitHub API first, then bounded raw fallbacks) · `product_price` (price + currency with optional selector scoping, `ignore_selectors`, and `track_stock` availability, daily schedule by default) · `list_items` (links under a CSS selector) · `json_field` (scalar or `[*]` wildcard JSONPath over `GET`/`POST` with encrypted custom `request_headers`) · `visual` (perceptual screenshot comparison: 256-bit pHash, threshold 8, `ignore_selectors` masks, `wait_selector`, before/after slider + `.diff.png` pixel-diff highlight) · `security_scan` (Cloudflare URL Scanner verdict + technology inventory; needs API token, plain HTTP only) · `html_meta` (title, meta tags, canonical/alternate URLs, JSON-LD types, script srcs; plain HTTP only). Also: point-and-click CSS-selector picker (with on-demand JS preview toggle), opt-in screenshots on signal changes (every run for `visual`), watch notes, up to 10 tags in UI and API, bulk CSV/JSON import/export with sitemap batch creation, adaptive scheduling, chartable scalar value history for `product_price` and `json_field` via `GET /api/v1/workspaces/{id}/monitors/{monitor_id}/value-history`, and a public status badge (`GET .../badge.svg`, no auth, the monitor UUID in the URL is the capability token). Details and limits: [docs/guides/monitoring-modes.md](docs/guides/monitoring-modes.md).

### Change intelligence

GitHub-style unified/split diffs plus readable views for list/price/value modes · optional AI summaries (heuristic default, any OpenAI-compatible gateway via `LLM_API_BASE`, catalog at `GET /api/v1/model-catalog`) · optional TypeSafe AI Decisions triage gate (`TYPESAFE_ENABLED`, model `jev-latest`) for noise rejection, category and impact scoring before summarization · per-monitor `watch_note` relevance filter marking routine noise `is_noise=true` (held in inbox, excluded from notifications/digests, fails open on LLM error) · plain-English semantic triggers · per-monitor `alert_config` JSONB: `track_stock`, `price_below`/`price_above` for `product_price`, `value_below`/`value_above` for scalar `json_field`, plus `percent_change`, `list_min_added`/`list_min_removed`, `min_diff_chars`, plain-text `keyword_must_include`/`keyword_must_exclude`, regex must/must-not-match (oversized, unparseable or >50 ms regexes suppress with an explicit reason) · per-plan daily notification quotas and a 60-minute failure-notice cooldown · change Q&A (`POST /changes/{id}/ask-ai`, 5/minute, text modes only — visual monitors return 400) · alerts inbox with `is_read`/`is_noise` and Signal/Unread/Noise filters.

### Alerting & delivery

Email (Resend), Slack and Discord webhooks with Send-test buttons · HMAC-signed (`X-MTW-Signature`) webhook deliveries with log and exponential backoff, secrets encrypted at rest · atomic outbox/webhook claiming with attempt caps and an abandoned-row reaper (no double-sends after retries) · daily/weekly workspace digests with noise excluded · failure alerts after N consecutive failures (`CONSECUTIVE_FAILURE_NOTIFY_THRESHOLD`).

### Data & observability

Logs page with outcome and monitor/date filters (`GET /api/v1/workspaces/{id}/runs`, 15s refresh) · CSV/JSON export (`GET /api/v1/workspaces/{id}/export/runs?format=csv\|json`, 20k cap, audited) · per-monitor SSE (1-hour lifetime, 15s heartbeats, Redis wakeup hints, 1.5s poll fallback without Redis) · change-activity card (7/14/30-day ranges, trend vs prior period) · Prometheus counters at `GET /metrics` for monitor totals, 24h runs/changes, and outbox/webhook backlog.

### Platform & security

RBAC (owner/admin/member/viewer), audit log, expiring invite links, workspace switching · `mtw_...` API keys · free/pro/business/enterprise quota tiers (`GET /api/v1/billing/plans` read-only catalog; Stripe billing removed) · managed or per-workspace BYO keys (`LLM_API_*`, `RESEND_API_KEY`) · opaque-token `/share/{token}` pages (unguessable, hashed at rest, expiring, no login) · brand-aware dashboard (logo/title/description/hero re-hosted, favicon fallback in inbox) · retention: unreferenced snapshots 30 days, referenced snapshot objects 90 days (`SNAPSHOT_OBJECT_RETENTION_DAYS`), runs 90 days, change events survive run cleanup (migration `015`) · SSRF-pinned fetcher with redirect re-validation, ReDoS/size-capped regexes, input length caps, HKDF-purposed crypto, [threat model](docs/security/threat-model.md).

### Cloudflare free tier (optional)

Opt-in and inactive until configured: R2 snapshots (`STORAGE_BACKEND=s3`), URL Scanner for `security_scan`, R2 screenshot CDN (`NEXT_PUBLIC_SCREENSHOT_CDN_URL`), cookie-less Web Analytics (`NEXT_PUBLIC_CF_BEACON_TOKEN`). The `share-cache` Worker's shipped configuration is inert (routes disabled, `CACHE_HOST` empty) until configured for your domain. Full setup: [docs/guides/cloudflare-free-features.md](docs/guides/cloudflare-free-features.md).

Monitor previews are snapshots from the last successful check, not live views. With `STORAGE_BACKEND=local` they live on the machine that ran the check; moving the database needs fresh runs (or S3 storage). Bot-protected, login-only, and private-network URLs can fail even if accepted. See [fetch reliability](docs/guides/monitoring-modes.md#fetch-reliability-and-previews).

</details>

## Tests & linting

Linux / macOS:

```bash
cd backend && source .venv/bin/activate
.venv/bin/ruff check app tests && .venv/bin/ruff format --check app tests && npx --yes pyright@1.1.414 app
.venv/bin/python -m pytest tests -q -m "not integration"
# Integration tests need TEST_DATABASE_URL pointing at a real Postgres:
# .venv/bin/python -m pytest tests -q -m "integration"

cd ../frontend
npm run lint      # tsc --noEmit && eslint .
npm test          # vitest run
npm run build
```

Windows (PowerShell):

```powershell
cd backend
.\.venv\Scripts\ruff check app tests
.\.venv\Scripts\ruff format --check app tests
npx --yes pyright@1.1.414 app
.\.venv\Scripts\python -m pytest tests -q -m "not integration"
cd ..\frontend
npm run lint; npm test; npm run build
```

[CI](.github/workflows/ci.yml) has six jobs: backend, backend-integration, migrations, frontend, workers, and container. They cover backend unit and Postgres-backed integration tests, Pyright type-checking, Alembic round-trip tests, frontend type-check, lint, test, build, Gitleaks, Cloudflare worker validation, and Docker image checks. The repository ruleset (`.github/rulesets/main.json`), not CI, is the source of truth for required checks; it lists all six checks, including the migrations job. CI remains the source of truth for job definitions and current test counts. A separate `Runtime Base Image` workflow (`.github/workflows/runtime-base.yml`) publishes the Dockerfile's `runtime-base` stage to GHCR keyed by a hash of that stage plus `backend/requirements.lock`; the container job pulls it when present and falls back to a local build, so it is not one of the six `ci.yml` checks.

## Contributing

`main` is protected by a repository ruleset (`.github/rulesets/main.json`): no force-push or branch deletion, and every change lands through a PR with the six ruleset-required checks green. No approving review is required, but CodeRabbit comments must be addressed or resolved before merging.

```bash
git switch -c my-change
# ... commit ...
git push -u origin my-change
gh pr create --fill
gh pr checks --watch
```

After editing the ruleset JSON, re-apply it:

```bash
gh api --method PUT repos/sunil-gumatimath/web-observer/rulesets/27852901 \
  --input .github/rulesets/main.json
```
