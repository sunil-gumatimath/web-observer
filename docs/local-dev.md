<p align="center">
  <img src="../assets/web-observer.svg" alt="Web Observer logo" width="320" />
</p>

# Local development & operations

You need:

1. **Python >=3.12** (`backend/pyproject.toml`; CI pins 3.12)
2. **Node.js 22** (Docker image and CI)
3. **PostgreSQL**, **Neon** cloud URL or local install
4. **Redis**, local install / WSL / Memurai

Snapshots go to `./data/snapshots`.

Part 1 (sections 1–7) is the runbook: how to get the stack up and what each
process is. Part 2 (sections 8–15) is the operational reference: environments,
release basics, service targets, Workers, secrets, retention, observability,
and the current state of hosting.

**Contents**

- [Port alignment](#port-alignment-important)
- [1. Database & Redis](#1-database--redis)
- [2. Backend env](#2-backend-env)
- [3. Backend venv + deps](#3-backend-venv--deps)
- [4. Start the stack: Docker, one container](#4-start-the-stack-docker-one-container)
- [5. Frontend env](#5-frontend-env)
- [6. Notable endpoints & behavior](#6-notable-endpoints--behavior-post-roadmap-additions)
- [7. Minimum set](#7-minimum-set)
- [8. Stack topology & environments](#8-stack-topology--environments)
- [9. Release basics](#9-release-basics)
- [10. Service targets](#10-service-targets)
- [11. Cloudflare Worker](#11-cloudflare-worker)
- [12. Secrets](#12-secrets)
- [13. Snapshot retention](#13-snapshot-retention-matches-backendappservicesretentionpy)
- [14. Observability correlation IDs](#14-observability-correlation-ids)
- [15. Production / hosting](#15-production--hosting)
- [Troubleshooting](#troubleshooting)
- [Tests & Linting](#tests--linting)

---

## Port alignment (important)

| Service | Default in this doc | Notes |
| --------- | --------------------- | -------- |
| Frontend | `3000` | `npm run dev` |
| API | `8002` | Match `NEXT_PUBLIC_API_BASE_URL` |
| Redis | `6379` | Required for workers |

If the UI shows **Failed to fetch**, the API is not listening or the frontend URL/port is wrong.

---

## 1. Database & Redis

### Neon (recommended for this project)

Set in `backend/.env`:

```env
DATABASE_URL=postgresql+psycopg://USER:PASS@ep-xxx.region.aws.neon.tech/neondb?sslmode=require
```

No local Postgres required. Neon can sleep when idle; first request may be slow.

### Local Postgres (optional)

```sql
CREATE USER monitor WITH PASSWORD 'monitor';
CREATE DATABASE web_observer OWNER monitor;
```

```env
DATABASE_URL=postgresql+psycopg://monitor:monitor@localhost:5432/web_observer
```

### Redis

- Redis, local install / WSL2 / Memurai / Scoop; default `redis://127.0.0.1:6379/0` (prefer the IPv4 literal over `localhost`, especially on Windows + WSL2)

**Redis inside WSL2** (Windows host, Linux VM) needs two adjustments:

| Symptom | Cause | Fix |
| ------- | ----- | --- |
| Every API request takes ~21 s; the log says `Rate limit storage unreachable - falling back to in-memory storage` | Windows resolves `localhost` to `::1` first, but WSL2 only forwards **IPv4** to the host, so each new connection stalls on the IPv6 attempt before falling back | Use the IPv4 literal: `REDIS_URL=redis://127.0.0.1:6379/0` |
| `Authentication required` / `NOAUTH Authentication required` | The WSL Redis has `requirepass` set | Put the password in the URL: `REDIS_URL=redis://:YOUR_PASSWORD@127.0.0.1:6379/0` |

Check the WSL side with `sudo grep -E '^\s*requirepass' /etc/redis/redis.conf`. If Windows→WSL forwarding breaks entirely, `wsl --shutdown` then `wsl` usually restores it.

**Auto-start (Docker only).** For `docker up`, nothing to do: Redis runs **inside the container** on `127.0.0.1:6379` (container-internal only — compose does not publish 6379 to the host, so host/WSL `redis-cli` cannot poke it; use `docker exec` or the container logs). Running processes manually still needs a host Redis (above). The container health check curls the API/frontend, not Redis directly.

---

## 2. Backend env

```powershell
cd backend
# copy from example if needed; prefer real Neon URL
# DATABASE_URL, REDIS_URL, STORAGE_BACKEND=local, INTERNAL_API_TOKEN, GitHub OAuth
```

`APP_ENV` must be set explicitly: an unset value is treated as production, not development. Outside development the startup guards require a pinned `SECRET_KEY` and `INTERNAL_API_TOKEN` and fail closed when they are missing (`backend/app/config.py`).
Dev values `development`/`dev`/`local`/`test`/`testing` auto-create tables via `create_all` (see `backend/app/main.py` lifespan); other values require `alembic upgrade head`. Copy `APP_ENV=development` from `.env.example` into `backend/.env` for local runs and set `APP_ENV=production` in prod.

---

## 3. Backend venv + deps

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install --require-hashes -r requirements-dev.lock
python -m playwright install chromium
```

`requirements-dev.lock` is the dev/test lock (includes pytest tooling);
`requirements.lock` is the production lock the Dockerfile installs with
`--require-hashes`. Locks are generated from `requirements.txt` /
`requirements-dev.in`; regenerate them when dependencies change.

Playwright Chromium is **required** for `js_required` monitors (checks routed to the Playwright browser queue).

---

## 4. Start the stack: Docker, one container

One image / one container runs the full stack via `docker/supervisord.conf` (API :8002, HTTP+notifications worker, AI enrichment worker, browser worker, scheduler, digest loop, retention loop, frontend :3000, and Redis on `127.0.0.1:6379` inside the container). On startup `docker/entrypoint.sh` validates the backend configuration (`APP_ENV`, `SECRET_KEY`, `INTERNAL_API_TOKEN`, `DATABASE_URL`) and runs `python -m app.migrate` (locked `alembic upgrade head`; set `WEB_OBSERVER_SKIP_MIGRATIONS=true` if migrations run as a separate release step). The image sets `WEB_OBSERVER_CHROMIUM_NO_SANDBOX=false` by default (override to `"true"` only on container runtimes without user namespaces):

```powershell
./scripts/docker-up.sh           # build + start (first run takes a few minutes)
./scripts/docker-up.sh logs -f   # follow all logs
./scripts/docker-up.sh down      # stop
```

Postgres is not containerised, `DATABASE_URL` in `backend/.env` points at a managed Neon database, so no second container is needed.

`NEXT_PUBLIC_*` values in `frontend/.env.local` are baked into the bundle at build time, so changes there require a rebuild: `./scripts/docker-up.sh up -d --build --force-recreate`. Because the image runs Next.js with `NODE_ENV=production`, signed-in `(app)/` routes fail closed without real GitHub OAuth credentials (`GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` in `backend/.env`).

Or start each process manually (working directory: `backend`, except frontend):

```powershell
# 1: API (port must match frontend NEXT_PUBLIC_API_BASE_URL)
.\.venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port 8002

# 2: HTTP + notifications
.\.venv\Scripts\dramatiq app.workers --queues http_checks notifications --processes 1 --threads 2
# separate process for slow LLM enrichment:
.\.venv\Scripts\dramatiq app.workers --queues ai_enrichment --processes 1 --threads 1

# 3: Browser / JS-rendered checks (Playwright), REQUIRED for js_required monitors
# Windows: always --threads 1 (sync Playwright is not multi-thread safe)
.\.venv\Scripts\dramatiq app.workers --queues browser_checks --processes 1 --threads 1

# 4: Scheduler (scheduled checks; manual Run now works without it)
.\.venv\Scripts\python -m app.scheduler
```

**Playwright isolation:** screenshots and JS fetches run in a **subprocess** (`app.services.playwright_job`) so Dramatiq cannot share broken pipes with Chromium. Without this, Windows often fails with:

`Screenshot failed: [Errno 9] Bad file descriptor`

When running processes manually outside Docker, digest and retention loops can be started separately (in the container `docker/supervisord.conf` runs both `--loop` jobs automatically):

```powershell
.\.venv\Scripts\python -m app.digest_job --loop
.\.venv\Scripts\python -m app.retention_job --loop   # or omit --loop for a single pass
```

Then start the frontend manually (when not using Docker):

```powershell
cd frontend
# NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8002
npm run dev
```

| URL | What |
| ----- | ------ |
| <http://127.0.0.1:3000> | UI |
| <http://127.0.0.1:8002/docs> | API docs |
| <http://127.0.0.1:8002/health> | API process |
| <http://127.0.0.1:8002/ready> | DB connectivity |
| <http://127.0.0.1:8002/metrics> | Prometheus metrics |

Tables are auto-created only when `APP_ENV` is explicitly set to a development/test value (`development`/`dev`/`local`/`test`/`testing`, see `backend/app/main.py` lifespan); other values require Alembic migrations. Keep `APP_ENV=development` in `backend/.env` for local runs. In prod set `APP_ENV=production` and run `alembic upgrade head`.

---

## 5. Frontend env

`frontend/.env.local`:

```env
NEXT_PUBLIC_API_BASE_URL=
API_PROXY_TARGET=http://127.0.0.1:8002
NEXT_PUBLIC_INTERNAL_API_TOKEN=dev-internal-token
# Optional: preselect a dev/seed workspace in the UI (internal-token mode only)
# NEXT_PUBLIC_DEV_WORKSPACE_ID=
# Optional: Cloudflare Web Analytics beacon (empty = beacon never loads)
# NEXT_PUBLIC_CF_BEACON_TOKEN=
# Optional: serve screenshots from a public R2 bucket CDN instead of the API proxy
# NEXT_PUBLIC_SCREENSHOT_CDN_URL=https://screenshots.example.com
```

GitHub OAuth credentials (`GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET`) belong in `backend/.env`, not `frontend/.env.local`. With GitHub OAuth keys set, the app requires **sign-in**; it will not fall back to the internal token for API calls. In Docker (`NODE_ENV=production`), `scripts/docker-up.sh` omits `NEXT_PUBLIC_INTERNAL_API_TOKEN` so signed-in routes always require GitHub OAuth.

1. Sign in with GitHub  
2. Create a monitor  
3. **Run now** (first success = baseline, no alert)

---

## 6. Notable endpoints & behavior (post-roadmap additions)

Selective highlights, not an API reference — see the OpenAPI UI at `http://127.0.0.1:8002/docs` for the full surface (including monitor import and monitors/changes exports in `routers/enterprise.py`).

| Capability | Endpoint / notes |
| ------------ | ------------------ |
| Change activity | `GET /api/v1/workspaces/{id}/changes/activity?days=14&include_noise=false`, per-day counts + per-category breakdown for the dashboard card (`days` 1–90, noise excluded by default, aggregated with SQL `GROUP BY` over the full range with no 20,000-row cap, null category → `uncategorized`) |
| Run logs | `GET /api/v1/workspaces/{id}/runs`, workspace-wide check history with outcome (`all`/`success`/`failed`/`changed`), monitor and date filters; `backend/app/services/run_logs.py` is the shared filter source of truth |
| Runs export | `GET /api/v1/workspaces/{id}/export/runs?format=csv\|json`, CSV/JSON export honouring the same filters as the logs list (20k-run cap, `runs.exported` audit entry) |
| Monitor SSE stream | `GET /api/v1/workspaces/{id}/monitors/{monitor_id}/events`, run-status/change events; 1-hour lifetime, 15s heartbeat, Redis ORM-wakeup hints from `app/services/live_events.py` (candidates: pipeline, workers, scheduler, reaper). Without Redis the publisher circuit-breaks and the stream falls back to a 1.5s poll tick |
| Bulk pause / resume | `POST /api/v1/workspaces/{id}/monitors/pause-all`, `.../resume-all` (resume re-schedules `next_run_at`) |
| Sitemap discovery / bulk create | `POST /api/v1/workspaces/{id}/monitors/discover-sitemap` (read-only URL list), then `POST /api/v1/workspaces/{id}/monitors/from-sitemap` (creates selected URLs through the bulk-import pipeline) |
| Pause / resume one monitor | `POST /api/v1/workspaces/{id}/monitors/{monitor_id}/pause`, `.../resume` (resume schedules `next_run_at` about 5s out) |
| Selector preview | `POST /api/v1/workspaces/{id}/monitors/selector-preview`, sanitized HTML for the point-and-click picker |
| Brand info | `POST /api/v1/workspaces/{id}/monitors/brand-info`, logo/title/description auto-fill |
| Change Q&A | `POST /api/v1/workspaces/{id}/changes/{change_id}/ask-ai`, ask a question about one change (5/minute; visual-mode changes are rejected with 400 — there is no text diff to ask about) |
| Status badge | `GET /api/v1/workspaces/{id}/monitors/{monitor_id}/badge.svg`, deliberately public SVG badge, no auth; both UUIDs must match and the monitor UUID acts as the capability token |
| Value history | `GET /api/v1/workspaces/{id}/monitors/{monitor_id}/value-history`: chartable series for `product_price` / `json_field` (`limit` 2-500; older snapshots are lazily backfilled from `parsed_value`) |
| Mark all read | `POST /api/v1/workspaces/{id}/alerts/read-all` |
| Snapshot download | `GET /api/v1/workspaces/{id}/snapshots/{snapshot_id}` |
| Raw snapshot | `GET /api/v1/workspaces/{id}/snapshots/{snapshot_id}/raw` (forced download with a sandboxed CSP, not an inline preview) |
| Prometheus metrics | `GET /metrics`, monitors total, runs/changes in 24h, outbox and webhook backlog (30/minute) |
| Model catalog | `GET /api/v1/model-catalog` (public list of selectable LLM models by provider) |
| Usage | `GET /api/v1/workspaces/{id}/usage` (workspace usage snapshot) |
| Plan limits | `GET /api/v1/billing/plans` (public plan/quota catalog backed by `backend/app/services/plans.py`) |
| Webhook retry | `POST /api/v1/workspaces/{id}/webhook-deliveries/{delivery_id}/retry` (re-enqueues a failed or pending delivery below the 5-attempt cap without resetting its attempt count; returns `retried: false` once `attempts >= 5`) |

Fetch behavior worth knowing while debugging:

- The SSRF-pinned fetcher tries **every** validated IP in turn, one dead CDN PoP won't fail a check; only connect-level errors trigger failover (`backend/app/services/fetcher.py:_pinned_stream`).
- `readme` monitors hit the GitHub API first (`ref`-pinned to the parsed `/tree/<branch>` branch when there is one, default branch otherwise), then fall back to raw probes bounded by a wall-clock budget (fits inside the worker's 120s time limit).
- LLM summaries fail over across `LLM_FALLBACK_MODELS`; `none` disables failover. The catalog default is the model list of the provider that `LLM_API_BASE` points at (see `backend/app/services/model_catalog.py`).
- The SandBase picker offers only free models (`deepseek/deepseek-v4.1-flash:free` recommended and `deepseek/deepseek-v4.1-flash-1214:free` failover, both `verified_at=400` in `backend/app/services/model_catalog.py`). `verified_at=400` gives them a 400-token output cap automatically via `output_cap_for` for reasoning overhead. Free availability and rate limits can change and free tiers may occasionally return 503 under load.
- `js_required` monitors use local Playwright only (plus optional Context.dev markdown/price fallback when `CONTEXT_DEV_API_KEY` is configured).
- `security_scan` monitors run on Cloudflare's edge via the URL Scanner (`CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_URLSCANNER_TOKEN`). With no token the check fails with a clear error instead of silently passing.
- Scheduled checks use each monitor's `timezone` field (default `UTC`, `backend/app/models/entities.py`). The scheduler resolves IANA names, falls back to UTC for unknown names, and measures sub-daily slots in elapsed UTC seconds since local midnight so both occurrences of a repeated DST fall-back hour get distinct slots and idempotency keys (`backend/app/scheduler.py`).
- Conditional `must_match`/`must_not_match` regexes are capped at 256 characters and 200,000 text characters, run with a 50 ms budget per window, and search both the head and tail of longer pages. A hit at a window cut is rechecked against the full text; invalid, oversized or timed-out patterns are indeterminate rather than a silent pass (`backend/app/services/conditional.py`).

### Snapshot previews on a second machine

A monitor's preview is rendered from the **last successful snapshot**, not a live iframe. With
`STORAGE_BACKEND=local`, the snapshot HTML/PNG lives at `LOCAL_STORAGE_PATH` (`./data/snapshots`)
on the machine that ran the check; the Postgres row only stores the object key and text preview.
Copying a database to another machine therefore leaves the preview broken until you either:

- click **Run now** for each monitor so this machine fetches and stores fresh snapshots, or
- switch to `STORAGE_BACKEND=s3` with a shared bucket.

The snapshot download endpoint requires the same auth as the rest of the API; a browser tab opened
directly at `raw_download_url` without a token will get 401. A monitor whose latest check failed
keeps its last successful snapshot, if one exists locally.

Optional env (defaults work locally):

```env
LLM_API_KEY=            # empty => heuristic summaries only
LLM_API_BASE=https://api.sandbase.ai/v1
LLM_MODEL=deepseek/deepseek-v4.1-flash:free
LLM_FALLBACK_MODELS=    # empty => catalog default for the active provider; "none" => primary only

AI_ASYNC_ENRICHMENT=false  # true => heuristic event first, ai_enrichment worker enriches then notifies; scheduler sweeps pending events older than 30m
STORAGE_BACKEND=local   # set to s3 + endpoint/keys for GCS/R2-compatible storage

# Screenshots in their own public bucket (R2 + CDN custom domain)
S3_SCREENSHOT_BUCKET=
```

Every supported variable is listed with its default in [`.env.example`](../.env.example).

---

## 7. Minimum set

| Process | Required? |
| --------- | ----------- |
| Redis | Yes (queue + rate limits) |
| DB (Neon or local) | Yes |
| API (`uvicorn`) | Yes |
| Worker HTTP + notifications | Yes for checks/alerts |
| Worker browser (`threads 1`) | Yes for `js_required` monitors |
| Scheduler | Yes for schedules; optional for manual Run now |
| Frontend | Yes for UI |

---

## 8. Stack topology & environments

What runs natively, one row per service:

| Service | Native |
| --------- | --------------------------------------- |
| `postgres` | Neon URL or local Postgres (`DATABASE_URL`) |
| `redis` | `localhost:6379` (WSL / Memurai) |
| `api` | `uvicorn app.main:app` (port 8002) |
| `scheduler` | `python -m app.scheduler` |
| `worker` | `dramatiq app.workers` (http_checks + notifications, plus a separate ai_enrichment worker) |
| `worker-browser` | `dramatiq app.workers --queues browser_checks` (`--threads 1`) |
| `digest` | `python -m app.digest_job --loop` (supervised in Docker; optional standalone loop locally) |
| `retention` | `python -m app.retention_job --loop` (supervised in Docker; optional standalone loop locally) |
| `web` | `next dev` (frontend, port 3000) |

Environments:

| Env | Purpose |
| ----- | --------- |
| local | Dev |
| test | CI automated |

Staging/production are not configured (hosting config removed).

## 9. Release basics

- Migrations via Alembic (`alembic upgrade head`), the schema's only source of truth
  (head revision: `035_brand_jsonb_snapshot_ws_idx`); container startup applies
  pending migrations automatically under a Postgres advisory lock unless
  `WEB_OBSERVER_SKIP_MIGRATIONS=true` is set
- Several downgrades are **not** restorations. Snapshot the database before
  rolling back past any of these, and prefer restoring that snapshot to running
  `alembic downgrade`:
  - `031_github_oauth_sessions` is one-way: its downgrade drops the GitHub
    linkage columns, `avatar_url`, and every session (all users must sign in
    again).
  - `029_notification_channel_unique` de-duplicated rows during the upgrade, so
    its downgrade only drops the unique constraint; the merged duplicate rows
    do not come back.
  - `034_drop_stripe_columns` re-adds `stripe_customer_id` /
    `stripe_subscription_id` as empty nullable columns; the recorded Stripe ids
    are gone. Stripe billing is not wired to anything any more, which is why the
    columns were dropped — do not downgrade expecting to resume billing.
  - `018_normalize_plain_http_js` and `033_normalize_user_emails` normalize data
    and have no-op downgrades: the pre-normalization values are unrecoverable by
    design (which rows carried the meaningless mode value, original email
    casing).
- Outside development (`APP_ENV` != `development`/`dev`/`local`/`test`/`testing`),
  `SECRET_KEY` must be at least `32` characters. When rotating an existing shorter
  `SECRET_KEY`, set the previous key in `PREVIOUS_SECRET_KEY` while rolling out the
  new key so existing encrypted BYO credentials, API keys, and invite/share links
  continue verifying until re-encrypted/re-issued.
- Outside development the API also refuses to boot unless `GITHUB_CLIENT_ID` /
  `GITHUB_CLIENT_SECRET` are set (the browser has no other sign-in path),
  `FRONTEND_URL` is an `https://` URL, `SESSION_COOKIE_SECURE` is not `false`,
  `SESSION_TTL_DAYS` is between 1 and 90, and `GITHUB_REDIRECT_URI` (when set) is
  same-origin with `FRONTEND_URL` — the OAuth state cookie is `SameSite=Lax`, so a
  split-origin deployment cannot complete login.
- Health/readiness probes (`/health`, `/ready` — checks DB connectivity and,
  outside dev/test, verifies `alembic_version` is at head)
- Prometheus metrics (`/metrics`, rate limited to 30/minute, cached for 30s):
  monitors total, runs and changes in the last 24h, outbox and webhook backlog
- In Docker, each Dramatiq worker also exposes Prometheus metrics on its own
  loopback port (`dramatiq_prom_port` 9191 for http/notifications, 9192 for AI,
  9193 for browser, in `docker/supervisord.conf`); `/metrics` above is the
  aggregated API endpoint
- Optional Sentry error tracking for the API (`SENTRY_DSN`)
- Digests are sent from the workspace's `digest_hour_utc` and still go out if the
  digest job was down at that hour, for up to 6 hours afterwards (per-channel
  idempotency keys prevent duplicates)
- Webhook deliveries retry only transient failures (network errors, 408/425/429,
  5xx) with 30s → 2m → 8m → 30m backoff, honouring integer `Retry-After` up to
  `3600`s (`max 5` attempts); other 4xx responses fail immediately. Scheduler
  passes rescue abandoned `processing` / stranded `pending` rows and lost delayed
  retries (`_RETRY_STUCK_SECONDS = 3900` for webhooks;
  `OUTBOX_RETRY_STUCK_SECONDS = 2700` / `OUTBOX_MAX_ATTEMPTS = 6` for outbox)
- Worker concurrency is fixed in `docker/supervisord.conf`: `--processes 1` with `--threads 2` for HTTP/notifications and `--threads 1` for AI and browser workers, not set via env.

## 10. Service targets

The operating targets this service is held to. These are the private-beta
acceptance thresholds, not aspirations, a regression against any of them is
a defect.

| Metric | Target |
| -------- | -------- |
| Successful eligible checks | ≥ 99% |
| Lightweight checks within 15s | ≥ 95% |
| Checks start within 5 min of schedule | ≥ 99% |
| Duplicate notifications | < 1 / 10,000 deliveries |
| Alerts rated useful | ≥ 90% |
| Cross-workspace incidents | 0 |
| Successful SSRF to blocked targets | 0 |
| 4-week workspace retention | ≥ 30% |

### Product and cost metrics to track

- Active monitors / workspaces
- Monitored domains
- Checks per day
- Changes detected
- Alert CTR / diff views
- Schedule → notification latency
- Monitors paused/deleted after noise
- Noise feedback rate
- WAU/MAU retention
- Trial → paid (when billing exists)
- Cost / 1,000 HTTP checks · Cost / 1,000 browser checks · Storage $ / workspace
  · Notification $ / workspace · AI $ / summary · Infra $ / active monitor

Per-workspace quota **values** (max monitors, checks/day, browser checks/day,
response size, storage, deliveries/day, per-domain rate and concurrency, API
rate limit) are not repeated here. Effective plan limits live in
`backend/app/services/plans.py` (served at `GET /api/v1/billing/plans`; Stripe checkout and webhook routes are removed). The only workspace/quota cap variable in [`.env.example`](../.env.example) is `MAX_WORKSPACES_PER_USER`: a per-user cap on user-created workspaces enforced on every create regardless of plan (`0` disables it).
The security rationale behind the limits lives in the
[threat model](security/threat-model.md).

## 11. Cloudflare Worker

The optional Worker lives in `workers/share-cache/` and is deployed separately from the app:

| Worker | Purpose | Source |
| ------ | ------- | ------ |
| `share-cache` | Opt-in edge cache Worker for public share pages and Next.js static assets (`/share/`, `/_next/static/`). `workers/share-cache/wrangler.toml` leaves `routes` commented out (`app.example.com` and `YOUR_CLOUDFLARE_ZONE_ID` placeholders) and sets `CACHE_HOST = ""` (fails closed, passing requests through). Configure your zone, routes, and `CACHE_HOST` before any deploy; this Worker is not part of the local Docker runtime. | `workers/share-cache/` |

This Worker is not required for the local Docker stack. The `share-cache` config in `workers/share-cache/wrangler.toml` leaves `routes` disabled and `CACHE_HOST` empty until configured for a domain you own.

## 12. Secrets

| Secret | Used by |
| -------- | --------- |
| `DATABASE_URL` | api, scheduler, workers |
| `REDIS_URL` | api, scheduler, workers |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | api |
| `S3_*` | api, workers, retention (optional object storage) |
| `TYPESAFE_API_KEY` | api + workers (TypeSafe AI decisions) |
| `CONTEXT_DEV_API_KEY` | api + workers (fetch failover and enrichment) |
| `CLOUDFLARE_ACCOUNT_ID` | workers (`security_scan` mode) |
| `SENTRY_DSN` | api (error tracking) |
| `RESEND_API_KEY` | notification worker |
| `SECRET_KEY` | api (encryption key + API-key HMAC, pin in production) |
| `INTERNAL_API_TOKEN` | admin (owner-equivalent break-glass, every environment; never expose to the browser) |
| `LLM_API_KEY` | api + workers (AI summaries, triage) |
| `CLOUDFLARE_URLSCANNER_TOKEN` | workers (`security_scan` mode) |

## 13. Snapshot retention (matches `backend/app/services/retention.py`)

| Data | Default |
| ---- | ------- |
| Raw HTML + normalized-text objects | 30 days (`SNAPSHOT_RETENTION_DAYS`, purged with unreferenced snapshots; 90 days via `SNAPSHOT_OBJECT_RETENTION_DAYS` for change-referenced snapshots while keeping DB row + preview) |
| Screenshot objects | 30 days (`SNAPSHOT_RETENTION_DAYS` for unreferenced; 90 days via `SNAPSHOT_OBJECT_RETENTION_DAYS` for change-referenced) |
| Snapshots (DB rows) | 30 days (`SNAPSHOT_RETENTION_DAYS`), **but** a snapshot still referenced as a change event's `new_snapshot` keeps its DB row & preview |
| Monitor runs | 90 days (`RUN_RETENTION_DAYS`) |
| Change events | 365 days (`CHANGE_EVENT_RETENTION_DAYS`; `0` keeps them forever). Since migration `015` a change event's `run_id` is `SET NULL`, so run cleanup does not destroy the alerts inbox. A snapshot referenced as a change's `new_snapshot` is kept while its event lives, and becomes purgeable with the normal snapshot window once the event ages out, events are deleted first, in the same pass. |
| Outbox / deliveries | Not purged by `retention_job` |

Sessions have a fixed TTL (`SESSION_TTL_DAYS`, max 90 outside development) and are revoked on logout, but there is no idle timeout, rotation, or revoke-all endpoint yet. A failed logout leaves the cookie valid until it expires; reload after a failed logout re-authenticates.

User delete monitor → delete associated history + batch-delete storage objects (`delete_objects()` in `backend/app/services/storage.py`, best-effort after commit).

> Retention is deliberately biased towards keeping the inbox: events outlive
> their snapshots by an order of magnitude, and a change event without its
> snapshot is still a usable record (title, impact, summary, diff summary).
> `CHANGE_EVENT_RETENTION_DAYS=0` removes the ceiling entirely.
> See `backend/app/services/retention.py`,
> `backend/tests/test_retention_events.py` and
> `backend/tests/test_queue_routing_retention_and_rule_windows.py`.

## 14. Observability correlation IDs

Always log these IDs, and never log page bodies, credentials, or sensitive
headers:

- `workspace_id`
- `monitor_id`
- `run_id`
- `change_event_id`
- `delivery_id`

## 15. Production / hosting

- No staging/production deploy target or pipeline is configured for the app itself (runs locally or via the all-in-one Docker container). `workers/share-cache/wrangler.toml` leaves `routes` commented out (`app.example.com` / `YOUR_CLOUDFLARE_ZONE_ID` placeholders) and `CACHE_HOST` empty until configured for your domain.
- Enterprise deploy and cloud hosting targets (Cloud Run, Cloud Build, Render, Vercel) are not configured.

---

## Troubleshooting

| Issue | Fix |
| ------- | ----- |
| **Failed to fetch** | API down or wrong port; start API; match `NEXT_PUBLIC_API_BASE_URL` |
| Stuck **Loading…** | Sign in with GitHub; hard-refresh; ensure API up |
| Hydration `rtrvr-ls` warning | Browser extension (Retriever); suppress or disable on localhost |
| Can't connect to DB | Neon awake? `sslmode=require`? `postgresql+psycopg://`? |
| Dramatiq / Redis errors | Start Redis; `REDIS_URL=redis://127.0.0.1:6379/0`; Windows→WSL forwarding flaps, `wsl --shutdown` then `wsl` |
| Limiter logs "storage unreachable - falling back" | Redis was down mid-traffic; rate limiting degraded to per-process in-memory (requests keep working, auto-recovers when Redis returns), restart Redis |
| `429` responses | API rate limits are enforced (default 60/min per verified principal or IP, stricter on decorated endpoints); check `Retry-After` |
| Visual: Bad file descriptor | Browser worker `--threads 1`; restart workers; Playwright install chromium |
| Visual: Executable doesn't exist | `python -m playwright install chromium` |
| Snapshot storage errors | `STORAGE_BACKEND=local` |
| `security_scan` monitor fails immediately | No `CLOUDFLARE_URLSCANNER_TOKEN` / `CLOUDFLARE_ACCOUNT_ID` on the server, the mode errors clearly rather than silently passing. Both are dashboard-only tokens. |
| Browser check fails but plain HTTP works | `js_required` uses local Playwright only; Browser Rendering failover is disabled until edge Chromium can be constrained to DNS-validated addresses. Check the local Playwright installation and browser-worker logs. |
| Screenshots 404 on the monitor page | The screenshot is still in the browser queue, the image is only stored once the change is captured. The visual diff slider retries with a cache-buster. Also check `S3_SCREENSHOT_BUCKET` vs `NEXT_PUBLIC_SCREENSHOT_CDN_URL` agree. |
| Frontend CORS | Dev defaults to `localhost:3000` and `127.0.0.1:3000`; outside dev, leaving `CORS_ORIGINS` unset trusts only `FRONTEND_URL` (explicit `CORS_ORIGINS` overrides it) |

---

## Tests & Linting

```powershell
# Backend (CI uses APP_ENV=development and a disposable Postgres via DATABASE_URL/TEST_DATABASE_URL)
cd backend
.\.venv\Scripts\ruff check app tests
.\.venv\Scripts\ruff format --check app tests
npx --yes pyright@1.1.414 app
.\.venv\Scripts\python -m pytest tests -q -m "not integration"
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\python -m pytest tests -q -m "integration"
.\.venv\Scripts\python -m pytest tests/test_migrations_round_trip.py -q -m "integration"

# Frontend
cd ..\frontend
npm run lint
npm test
npm run build

# Cloudflare Worker (config validation only, not part of the local Docker runtime)
cd ..\workers\share-cache
npm test
npx --yes wrangler@4 deploy --dry-run --config wrangler.toml --outdir "$env:TEMP\share-cache"

# Container (from the repo root)
cd ..\..
docker compose config --quiet
docker buildx build --load --tag web-observer:ci --build-arg NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8002 .
```
