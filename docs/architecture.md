<p align="center">
  <img src="../assets/web-observer.svg" alt="Web Observer logo" width="380" />
</p>

# Web Observer: Architecture as UML

Generated from a code review of the `backend/` and `frontend/` trees.
Stack: FastAPI + Dramatiq/Redis workers, Next.js, Neon Postgres, GitHub OAuth, Resend, local-disk (or S3-compatible) object storage, optional Playwright.

**Contents**

- [1. Component / Deployment Diagram](#1-component--deployment-diagram)
- [2. Backend Module Structure (Package Diagram)](#2-backend-module-structure-package-diagram)
- [3. Data Model (Class Diagram / ERD)](#3-data-model-class-diagram--erd)
- [4. Sequence Diagram: Scheduled Live Check](#4-sequence-diagram-scheduled-live-check)
- [5. Sequence Diagram: Manual / API-Triggered Run](#5-sequence-diagram-manual--api-triggered-run)
- [6. Pipeline Decision Flow (Activity Diagram)](#6-pipeline-decision-flow-activity-diagram)
- [7. Frontend Architecture & Brand System](#7-frontend-architecture--brand-system)
- [Notes](#notes)

## 1. Component / Deployment Diagram

```mermaid
flowchart TB
    subgraph Client
        UI["Next.js Frontend :3000"]
    end
    subgraph APIProc["API process (uvicorn)"]
        API["FastAPI app.main:app\n/health /ready /api/v1/*"]
        AUTH["auth.py\nGitHub OAuth cookie + mtw_ API keys + X-Internal-Token"]
        RUNS["routers/monitors.py, routers/monitors_history.py, routers/monitors_live.py\nGET /workspaces/{id}/runs (Logs) + CSV/JSON\nexport via services/run_logs.py"]
        LIVE["SSE stream\nGET /monitors/{id}/events\n1h lifetime, 15s heartbeats,\n1.5s poll-tick fallback"]
    end
    subgraph SchedProc["Scheduler process"]
        SCHED["app.scheduler\nclaim_due_monitors + lease + reap"]
    end
    subgraph WorkerProc["Worker processes (dramatiq)"]
        HTTPW["run_http_check (http_checks)"]
        BROWW["run_browser_check (browser_checks)\nPlaywright"]
        NOTIFW["deliver_outbox_message (notifications)"]
        WEBHW["deliver_webhook_message (notifications)"]
        AIEW["enrich_change_event (ai_enrichment)"]
        BRANDW["enrich_monitor_brand (http_checks)"]
        BRANDPW["capture_brand_preview (browser_checks)"]
        ALERTSW["capture_alert_screenshot (browser_checks)"]
        RUNSW["capture_run_screenshot (browser_checks)"]
    end
    subgraph LoopProc["Standalone loop processes (not dramatiq)"]
        DIGEST["python -m app.digest_job [--loop]\npoll digest_poll_seconds=300s"]
        RETENT["python -m app.retention_job [--loop]\nsnapshot_retention_days=30 / object_retention=90 /\nrun_retention_days=90 / change_event_retention_days=365 /\nretention_poll_seconds=21600s"]
    end
    subgraph External
        GITHUB["GitHub OAuth 2.0"]
        RESEND["Resend (email)"]
        CHAT["Slack / Discord webhooks"]
        TARGET["Monitored web pages"]
    end
    subgraph Edge["Cloudflare edge (optional, $0 tier)"]
        CFS["Worker: share-cache\nedge cache for /share/ + /_next/static/\n(only when CACHE_HOST is set)"]
        SCAN["Cloudflare URL Scanner\nsecurity_scan mode verdicts"]
    end

    NEO[("Neon Postgres")]
    REDIS[("Redis\nDramatiq broker · rate limits ·\nSSE wakeup pub/sub (best-effort hints)")]
    OBJ[("Object storage\nlocal disk or S3 snapshots")]

    UI -->|"HTTPS + session cookie / mtw_ key"| API
    UI -->|"opens SSE /monitors/{id}/events\n+ receives run-status events"| LIVE
    UI -->|"public share pages + /_next/static/"| CFS
    CFS -->|"cached response"| UI
    API --> AUTH
    AUTH --> GITHUB
    API --> NEO
    API --> RUNS
    SCHED --> NEO
    SCHED -->|"enqueue_check"| REDIS
    API -->|"manual run / import"| REDIS
    REDIS -->|"http_checks"| HTTPW
    REDIS -->|"browser_checks"| BROWW
    REDIS -->|"notifications"| NOTIFW
    REDIS -->|"notifications"| WEBHW
    REDIS -->|"ai_enrichment"| AIEW
    REDIS -->|"http_checks"| BRANDW
    REDIS -->|"browser_checks"| BRANDPW
    REDIS -->|"browser_checks"| ALERTSW
    REDIS -->|"browser_checks"| RUNSW
    HTTPW -.->|"run-status writes publish\nafter_flush wakeup hints"| REDIS
    LIVE -->|"re-reads authoritative\nrun state every tick"| NEO
    HTTPW -->|"fetch_url"| TARGET
    BROWW -->|"fetch_url_browser / screenshot"| TARGET
    HTTPW -->|"security_scan mode"| SCAN
    SCAN --> HTTPW
    HTTPW --> NEO
    BROWW --> NEO
    AIEW --> NEO
    BRANDW --> NEO
    HTTPW --> OBJ
    BROWW --> OBJ
    BRANDW --> OBJ
    DIGEST --> NEO
    DIGEST --> RESEND
    RETENT --> NEO
    RETENT --> OBJ
    API -->|"GET /api/v1/public/assets/{object_key}\n(brand-assets/ + screenshots/ only)"| OBJ
```

## 2. Backend Module Structure (Package Diagram)

```mermaid
flowchart LR
    subgraph App["backend/app"]
        main["main.py\nrouter wiring"]
        auth["auth.py\nprincipal + rbac"]
        db["db.py\nengine/Session"]
        cfg["config.py"]
        sch["schemas.py\nPydantic IO"]
        rt["routers/\nmonitors, monitors_history, monitors_live\n(SSE stream + runs), workspaces,\nnotifications, sharing (public share + invites),\nenterprise (import/exports, keys, webhooks,\nplan catalog, audit, members), internal"]
        svc["services/\nfetcher, pipeline, diffing,\nextract, ai_summary, webhooks,\nemail, storage, usage, plans,\ndigest, run_logs, live_events,\nbulk_import, api_keys, audit,\nbranding, domain_guard, run_reaper,\ncontext_dev, model_catalog, ssrf helpers..."]
        wk["workers/\nbroker, checks, browser_checks,\nnotifications, webhooks, ai_enrich,\nbranding, run_guard, enqueue"]
        mdl["models/\nORM entities, __init__ installs\ninstall_orm_hooks(): every process\npublishing status writes →\nRedis wakeup hints"]
        sec["security/ssrf.py"]
        sched["scheduler.py"]
        jobs["digest_job.py\nretention_job.py"]
    end
    rt --> auth
    rt --> svc
    rt --> db
    wk --> svc
    wk --> db
    svc --> sec
    svc --> db
    svc --> mdl
    wk --> mdl
    sched --> mdl
    sched --> wk
    sched --> db
    jobs --> svc
    main --> rt
    main --> db
```

## 3. Data Model (Class Diagram / ERD)

Abbreviated: operational/timestamp/lease fields omitted; only load-bearing columns shown.

```mermaid
classDiagram
    class User {
        +UUID id
        +String github_user_id
        +String github_login
        +String avatar_url
        +String email
    }
    class Workspace {
        +UUID id
        +String name
        +String plan  free|pro|business|enterprise
        +String digest_cadence  none|daily|weekly
        +bool ai_summaries_enabled
        +String plan_status
        +String llm_api_key / llm_api_base / llm_model / resend_api_key  (per-workspace BYO keys)
    }
    class WorkspaceMember {
        +UUID id
        +UUID workspace_id
        +UUID user_id
        +String role  owner|admin|member|viewer
    }
    class Monitor {
        +UUID id
        +UUID workspace_id
        +String url
        +String mode  page_content|site_links|product_price|list_items|json_field|visual|rss_feed|readme|security_scan|html_meta
        +String css_selector  (required for list_items/json_field; optional scope for page_content/product_price/visual)
        +String wait_selector  (optional SPA selector to wait for, migration 026)
        +bool js_required  (routing hint, needs_browser() has final say)
        +String timezone  (IANA name, DST-aware schedule slots; default UTC)
        +String http_method  (GET or POST, migration 026)
        +String request_headers_ciphertext  (enc:v2 encrypted custom HTTP headers, migration 026)
        +String request_body  (optional POST body, migration 026)
        +bool screenshots_enabled  (capture screenshot on signal)
        +String watch_note  (AI triage hint)
        +String semantic_trigger  (plain-English alert rule)
        +JSON ignore_selectors
        +JSON ignore_regexes
        +JSON alert_config  (conditional thresholds, track_stock, keywords, migration 011)
        +JSON brand  (title/description/logo_url/hero_url)
        +JSON tags  (up to 10 strings, migration 013; UI + API + bulk import)
        +int schedule_interval_minutes
        +bool enabled
        +int config_version
        +DateTime next_run_at
        +String lease_owner
    }
    class MonitorConfigVersion {
        +UUID id
        +UUID monitor_id
        +int version
    }
    class MonitorRun {
        +UUID id
        +UUID monitor_id
        +UUID workspace_id
        +String status  scheduled|queued|running|succeeded|failed|cancelled|skipped
        +String content_hash
        +UUID snapshot_id
    }
    class Snapshot {
        +UUID id
        +UUID monitor_id
        +UUID run_id
        +String content_hash
        +float parsed_value  (migrations 020/021, nullable)
        +String parsed_value_mode  (migration 021, nullable)
        +String raw_object_key
        +String text_object_key
        +UUID workspace_id
        +String content_type
        +int byte_size
    }
    class ChangeEvent {
        +UUID id
        +UUID monitor_id
        +UUID run_id  (nullable, migration 015 SET NULL; events survive run/monitor cleanup)
        +UUID new_snapshot_id
        +UUID previous_snapshot_id
        +String previous_hash / new_hash
        +bool ai_enrichment_pending  (async enrichment in flight, migration 027)
        +String diff_summary
        +String ai_summary  (the model's own summary; a marker line prefixes it when the change was held back)
        +String title  (migration 012)
        +String impact  critical|high|medium|low (012)
        +float confidence  0.0-1.0 (012)
        +bool is_noise
        +String noise_reason  (triage reason on the marker line of ai_summary, no dedicated column)
        +bool is_read
    }
    class NotificationChannel {
        +UUID id
        +UUID workspace_id
        +String type  email|slack|discord
        +String address
    }
    class NotificationOutbox {
        +UUID id
        +UUID change_event_id
        +UUID channel_id
        +String status  pending|processing|sent|failed
    }
    class NotificationDelivery {
        +UUID id
        +UUID outbox_id
        +String provider_message_id
    }
    class WebhookEndpoint {
        +UUID id
        +UUID workspace_id
        +String url
        +String secret  (encrypted at rest, migration 014)
    }
    class WebhookDelivery {
        +UUID id
        +UUID endpoint_id
        +String event_type
    }
    class ApiKey {
        +UUID id
        +UUID workspace_id
        +String key_hash
        +String key_prefix
        +String role  viewer|member|admin, never owner (migration 024)
        +DateTime revoked_at
    }
    class ShareLink {
        +UUID id
        +UUID workspace_id
        +UUID monitor_id
        +String token_hash  (opaque token in URL, hash stored)
        +String token_prefix
        +String note  (optional, migration 016)
        +bool enabled
    }
    class WorkspaceInvite {
        +UUID id
        +UUID workspace_id
        +String token_hash
        +String token_prefix
        +String role
        +int max_uses
        +int use_count
    }
    class AuditLog {
        +UUID id
        +UUID workspace_id
        +String action
    }
    class UsageCounter {
        +UUID id
        +UUID workspace_id
        +int checks_count
        +int notifications_count
        +int storage_bytes
    }

    User "1" --> "*" WorkspaceMember
    Workspace "1" --> "*" WorkspaceMember
    Workspace "1" --> "*" Monitor
    Workspace "1" --> "*" NotificationChannel
    Workspace "1" --> "*" WebhookEndpoint
    Workspace "1" --> "*" ApiKey
    Workspace "1" --> "*" AuditLog
    Workspace "1" --> "*" UsageCounter
    Workspace "1" --> "*" ShareLink
    Workspace "1" --> "*" WorkspaceInvite
    Monitor "1" --> "*" ShareLink
    Monitor "1" --> "*" MonitorConfigVersion
    Monitor "1" --> "*" MonitorRun
    MonitorRun "1" --> "0..1" Snapshot
    ChangeEvent "1" --> "0..1" Snapshot : new (new_snapshot_id)
    ChangeEvent "1" --> "0..1" Snapshot : previous (previous_snapshot_id)
    ChangeEvent "1" --> "*" NotificationOutbox
    NotificationChannel "1" --> "*" NotificationOutbox
    NotificationOutbox "1" --> "*" NotificationDelivery
    WebhookEndpoint "1" --> "*" WebhookDelivery
```

## 4. Sequence Diagram: Scheduled Live Check

```mermaid
sequenceDiagram
    participant U as Monitor detail (UI)
    participant SSE as API SSE stream
    participant S as Scheduler
    participant DB as Postgres
    participant R as Redis
    participant W as Check Worker
    participant G as ssrf/domain_guard
    participant F as Fetcher / Playwright
    participant P as Pipeline
    participant BW as Browser Worker
    participant OBJ as Object Storage
    participant N as Notification Worker
    participant WH as Webhook Worker
    participant EXT as Resend/Slack/Targets

    U->>SSE: open GET /workspaces/{ws}/monitors/{id}/events
    note over SSE: 1h lifetime · 15s heartbeat · Redis hints wake it early,<br/>else it re-reads DB on a 1.5s poll tick

    S->>DB: claim_due_monitors (SELECT .. FOR UPDATE SKIP LOCKED)
    DB-->>S: due monitors (lease 60s, next_run bumped)
    S->>R: enqueue_check(run_id, needs_browser)
    R->>W: run_http_check / run_browser_check
    W->>DB: load MonitorRun + Monitor
    W->>G: assert_domain_allowed + acquire_domain_slot
    W->>F: fetch_url / fetch_url_browser
    F-->>W: FetchResult(text, status_code, latency)
    W->>P: apply_fetch_result(monitor, run, result)
    P->>OBJ: put_bytes(raw html + normalized .txt)
    P->>DB: insert Snapshot (content_hash)
    P->>DB: find prev SUCCEEDED run (same config_version)
    alt no prev run
        P-->>W: PipelineResult(is_baseline=true)
    else content_hash equal, or visual mode pHash within visual_phash_threshold
        P-->>W: PipelineResult(unchanged=true)
    else content differs
        P->>P: should_alert() in conditional.py over alert_config
        alt threshold not met (conditional suppression)
            P->>DB: insert ChangeEvent (is_noise=true, ai_summary=[Conditional] reason)
            P-->>W: PipelineResult(noise early-return in _queue_notifications, no outbox/webhook)
        else threshold met
            P->>P: enrich_change with watch_note triage + semantic_trigger
            P->>DB: insert ChangeEvent (+ AI summary, title/impact/confidence)
            alt AI-triaged noise
                P-->>W: PipelineResult(noise early-return, no outbox/webhook)
            else signal
                P->>P: store screenshots/<monitor_id>/<run_id>.png key only (screenshot_path assigned in pipeline.py _queue_notifications)
                P->>DB: insert NotificationOutbox per channel
                P->>DB: insert WebhookDelivery per endpoint
                W->>R: deliver_outbox_message.send(oid)
                W->>R: deliver_webhook_message.send(wid)
                R->>N: deliver email/slack/discord
                N->>EXT: send via Resend/Slack/Discord
                R->>WH: POST signed (X-MTW-Signature) payload
            end
    note over W,BW: after terminal commit, screenshots_enabled enqueues<br/>capture_alert_screenshot on browser_checks (_enqueue_alert_screenshot in pipeline.py;<br/>deferred to ai_enrich after enrichment in the async path);<br/>succeeded browser runs enqueue capture_run_screenshot (run_browser_check in workers/browser_checks.py)
        end
    end
    note over W,P: terminal status staged only on committed paths.<br/>The pre-commit reaper fence probes it via a fresh session<br/>so a run's own staged state is never seen as external news
    W->>DB: RunStatus = succeeded/failed + run_guard outcome
    DB-->>R: after_flush publishes wakeup hint (live_events.py, best-effort)
    R-->>SSE: subscriber wakes ahead of the poll tick
    SSE->>DB: re-read run + change state (authoritative)
    SSE-->>U: push run-status / detail refresh
    W->>G: release_domain_slot
```

## 5. Sequence Diagram: Manual / API-Triggered Run

```mermaid
sequenceDiagram
    participant UI as Frontend
    participant API as FastAPI (routers)
    participant DB as Postgres
    participant R as Redis
    participant W as Check Worker (as above)

    UI->>API: POST /monitors {url, mode, ...}
    API->>API: require_workspace_member + plan quota
    API->>API: validate_url_for_fetch (SSRF)
    API->>DB: insert Monitor + MonitorConfigVersion v1
    API-->>UI: 201 MonitorOut

    UI->>API: POST /monitors/{id}/run
    API->>DB: assert_can_run_check (usage quota)
    API->>DB: insert MonitorRun (status=queued)
    API->>R: enqueue_check(run_id, needs_browser)
    API-->>UI: 202 ManualRunOut (run_id)
    R->>W: (continues as Sequence 4)
```

## 6. Pipeline Decision Flow (Activity Diagram)

```mermaid
flowchart TD
    A[FetchResult] --> B{status >= 400?}
    B -->|yes| F1[Run FAILED\nhttp_client/server_error]
    B -->|no| C[extract_normalized by mode\npage_content / site_links / product_price /\nlist_items / json_field / rss_feed /\nreadme / visual / security_scan / html_meta]
    C --> D{extraction OK\nand non-empty?}
    D -->|no| F2[Run FAILED\nextraction_failed]
    D -->|yes| E[content_hash + store raw + Snapshot]
    E --> G{prev SUCCEEDED run\nsame config_version?}
    G -->|none| H[(BASELINE\nset, no alert)]
    G -->|exists| I{content_hash equal?\nvisual: pHash within visual_phash_threshold}
    I -->|yes| J[(UNCHANGED\nno alert)]
    I -->|no| K[compute diff / list diff / value diff]
    K --> T{should_alert?\nconditional.py over alert_config}
    T -->|threshold not met| S[(NOISE, ChangeEvent is_noise=true\nConditional reason, no notify\nnoise early-return in _queue_notifications)]
    T -->|met| L[enrich_change, AI summary + title/impact/confidence\nwatch_note triage + semantic_trigger]
    L --> Q{AI-triaged noise?}
    Q -->|yes| S
    Q -->|no signal| V[store screenshots/<monitor_id>/<run_id>.png key\npipeline.py _queue_notifications screenshot_path key]
    V --> C2{cooldown / flapping guard?\nservices/conditional.py check_rate_limits}
    C2 -->|suppressed| S3[(change recorded, notify skipped)]
    C2 -->|allowed| M[queue NotificationOutbox\nper enabled channel]
    M --> N[enqueue WebhookDelivery\nper enabled endpoint]
    N --> O[(CHANGE DETECTED\nnotify out)]
    O --> POST[after terminal commit\nenqueue capture_alert_screenshot\non browser_checks queue]
    POST --> SHOT[(browser worker captures bytes\nand attaches to pending outbox)]
```

## 7. Frontend Architecture & Brand System

```mermaid
flowchart TB
    subgraph BrandSrc["Brand Source of Truth, assets/"]
        SVG["web-observer.svg 380×72 wordmark"]
    end
    subgraph NextApp["Next.js App Router, frontend/src/app"]
        ICON["icon.svg → /icon.svg\napple-icon.svg → /apple-icon.svg\nopengraph-image.svg → /opengraph-image.svg"]
        MANIFEST["manifest.ts → /manifest.webmanifest"]
        LAYOUT["layout.tsx\nmetadata.icons + openGraph"]
    end
    subgraph Components["Components, frontend/src/components"]
        LOGO["logo.tsx\nLogoIcon (Quadrant Stamp: 4 cells)\nLogo (lowercase web / observer)"]
        SHELL["shell.tsx → HeaderLogo\n+ page.tsx / sign-in / sign-up"]
    end

    SVG -->|"same mark, maintained by hand in src/app"| ICON
    LAYOUT --> ICON
    LAYOUT --> MANIFEST
    LOGO --> SHELL
    ICON -->|"file-based metadata route"| SHELL
```

**Brand spec: `assets/web-observer.svg` / `frontend/src/app/icon.svg` / `LogoIcon` in `frontend/src/components/logo.tsx`**

* Wordmark asset: `web-observer.svg` is `380×72`, a lowercase `web / observer` breadcrumb plus a tagline, with a dark-scheme `@media` block.
* React: `Logo` renders lowercase `web / observer` using CSS variables (`--fg`, `--ink-tertiary`, `--ink-subtle`) and a mono slash; `LogoIcon` inlines the Quadrant Stamp mark (four cells: baseline, changed in indigo, outlined, subtle history). `shell.tsx` passes `iconSize={32}`. There is no copy-on-build step in the Dockerfile.
* Assets: `assets/web-observer.svg` is used in docs/README headers; app icons live in `frontend/src/app/` as Next.js file-based metadata routes.

## Notes

* **Auth modes** (`auth.py`): GitHub OAuth session cookie (`wo_session`), workspace API keys (`mtw_...`), and internal token (`X-Internal-Token`), which is owner-equivalent in every environment and meant for server-side admin/tools. RBAC via `require_workspace_member` / `require_role(min_role)`.
* **Mode routing** (`needs_browser()` in `models/entities.py`, `enqueue_check()` in `workers/enqueue.py`, `_reject_js_for_plain_http_modes()` in `schemas.py`): `needs_browser()` decides the queue, so a visual monitor always runs on `browser_checks` and every plain-HTTP mode stays on `http_checks` even if the stored `js_required` flag is set. `enqueue_check()` only dispatches that boolean; the schema rejects `js_required` for all five plain-HTTP modes (`site_links`, `rss_feed`, `readme`, `security_scan`, `html_meta`).
* **Outbox pattern**: change detection writes `NotificationOutbox` + `WebhookDelivery` rows, then workers fan out. This decouples detection from delivery and gives at-least-once send with retry (`max_retries=5`).
* **Rate limiting** (`app/rate_limit.py`): default 60/min per verified principal (or IP), enforced on every route by `SlowAPIMiddleware` (decorated endpoints keep stricter limits). Counters are shared via Redis; when Redis is unreachable the limiter **fails open** to per-process in-memory counters with automatic recovery (`in_memory_fallback_enabled`), so a Redis outage cannot turn unrelated requests into 500s.
* **Delivery reliability (review follow-ups)**: outbox and webhook sends claim rows atomically (`PENDING→PROCESSING`) with attempt caps (`6` outbox, `5` webhook) and scheduler-driven reapers that rescue stuck `processing` rows, stranded `attempts == 0` `pending` rows, and lost delayed retries (`OUTBOX_RETRY_STUCK_SECONDS = 2700` in `workers/notifications.py`; `_RETRY_STUCK_SECONDS = 3900` > `3600`s `Retry-After` cap in `services/webhooks.py`), or mark exhausted rows `failed`. Usage counters use Postgres `ON CONFLICT` upserts + atomic increments; `domain_guard` (`assert_domain_allowed`, `acquire_domain_slot`, `release_domain_slot`) and `run_browser_check` pre-claim quota checks fail open on Redis outages so transient Redis errors never turn checks into terminal failures. Pre-claim quota denials use a widened `fail_run` fence (`scheduled`/`queued`/`running`), `execute_monitored_run` returns a `bool` outcome so failed browser runs skip `capture_run_screenshot`, and `run_guard` / `run_reaper` fence transitions with conditional `UPDATE ... WHERE status` checks to prevent double-sends after retries.
* **SSRF guard** (`security/ssrf.py`): blocks private/loopback/link-local/metadata IPs and credentialed URLs before any fetch; redirects are re-validated in the fetcher. The pinned fetcher (`services/fetcher.py:_pinned_stream` inside `_stream_pinned_with_redirects`) tries every validated IP in turn, so one dead CDN PoP can't fail a check, only connect-level errors trigger failover. `readme` monitors hit the GitHub API first (`ref`-pinned to the parsed `/tree/<branch>` branch when there is one, default-branch otherwise), then fall back to raw probes bounded by a wall-clock budget.
* **`security_scan` mode** (`services/security_scan.py`): the URL is submitted to the Cloudflare URL Scanner and the result is flattened into a deterministic one-fact-per-line digest (`malicious=`, `categories=`, `tags=`, `task.status=`, `task.apexDomain=`, `certificate=`, `server=`, `asn=`, `tech=`). Volatile counters are deliberately excluded so an unchanged page does not alert on noise, and the fact list diffs as an item set. The mode needs `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_URLSCANNER_TOKEN`; without a token the check fails loudly instead of silently passing. It renders on Cloudflare's edge, so `js_required` is rejected.
* **Screenshot storage** (`services/storage.py`): object keys starting with `screenshots/` route to `S3_SCREENSHOT_BUCKET` when it is set, so screenshots can live in a separate public bucket behind a CDN custom domain (`NEXT_PUBLIC_SCREENSHOT_CDN_URL`) while snapshots and brand assets stay in the primary bucket behind the API's asset proxy. The bucket is chosen per key, not per process.
* **Visual change detail** (`get_change` in `routers/monitors_history.py`): for `visual` monitors the change-detail response carries `previous_run_id` (from the previous snapshot's run), `diff_screenshot_url` (`screenshots/<monitor_id>/<run_id>.diff.png` highlight overlay generated after alert/webhook enqueueing), and a perceptual-hash diff built by `services/visual.py:visual_diff_summary` using the threshold recorded in `diff_summary` at capture time instead of mutating historical comparisons on config edits; `GET .../snapshots/{id}` exposes `run_id` too. The UI keys screenshots by run, `screenshots/<monitor_id>/<run_id>.png`, so the before/after pair is the pair that was actually compared, not the two newest screenshots. When only one change exists, monitor detail falls back to the preceding succeeded run as the baseline.
* **Observability**: `GET /metrics` serves Prometheus-compatible text (monitors total, runs and changes in the last 24h, outbox and webhook backlog). The global default is 60/minute per principal (the `default_limits` in `app/rate_limit.py`); `/metrics` is a stricter exception at 30/minute (`@limiter.limit("30/minute")` in `main.py`). The rendered body is cached in-process for 30 seconds so scrapes cannot turn into repeated table scans. Setting `SENTRY_DSN` enables Sentry error tracking for the API process (`app/observability.py`; credential headers and cookies are scrubbed before events are sent).
* **Newer endpoints not in the diagrams above**: `GET .../runs` (workspace run logs, shared filters via `services/run_logs.py`), `GET .../export/runs` (CSV/JSON, 20k-run cap, audited), `GET .../monitors/{id}/events` (SSE live run status), `GET .../changes/activity` (dashboard card), `POST .../monitors/pause-all` / `resume-all`, `POST .../monitors/selector-preview` + `.../brand-info` (picker + brand auto-fill), `POST .../alerts/read-all`, `GET .../snapshots/{id}`, `POST .../changes/{id}/ask-ai` (change Q&A), `GET .../monitors/{id}/badge.svg` (public status badge), `GET .../monitors/{id}/value-history` (price/JSON series), `GET .../workspaces/{id}/usage`, `POST .../monitors/discover-sitemap` + `.../from-sitemap` (sitemap discovery and bulk create), `POST .../monitors/{id}/pause` + `.../resume`, `GET .../snapshots/{id}/raw`, `GET /model-catalog` (public LLM model catalog), `GET /billing/plans` + `POST .../webhook-deliveries/{id}/retry` (read-only plan catalog — Stripe billing removed — and webhook retries), `GET /metrics` (Prometheus).
* **Live status streaming** (`services/live_events.py`): an ORM `after_flush` hook installed in `models/__init__.py` publishes best-effort Redis hints on every `MonitorRun.status` write site (pipeline, workers, scheduler, reaper), one hook instead of ~15 instrumented call sites. The SSE endpoint always re-reads authoritative state from Postgres before emitting, so a lost or spurious hint changes latency only, never correctness. Without Redis the publisher circuit-breaks and the stream falls back to a 1.5s poll tick.
* **Run-status staging** (`services/pipeline.py`): the terminal `SUCCEEDED` status is staged only on paths that commit immediately, so the pre-commit reaper fence never reads a run's own staged value as external news (a reaper bug once rolled back genuine changes on the *changed* path); the fence probe goes through a fresh session.
* **Async AI enrichment (opt-in, `AI_ASYNC_ENRICHMENT=true`)**: the pipeline commits a heuristic ChangeEvent with `ai_enrichment_pending=true` and enqueues `enrich_change_event` on `ai_enrichment`; that worker enriches in place, then queues notifications (noise/quota/cooldown via `_queue_notifications`). If the worker dies or retries exhaust (`on_retry_exhausted=recover_exhausted_enrichment`), notifications are queued from the committed heuristic summary instead of being lost; the scheduler also sweeps pending events older than 30 minutes (`recover_stale_ai_enrichments`). Default is inline enrichment (`false`), which is what the sequences above show.
* **AI enrichment providers**: `services/typesafe_decisions.py` implements the optional TypeSafe AI Decisions gatekeeper (`TYPESAFE_ENABLED`, `TYPESAFE_API_KEY`, `TYPESAFE_API_BASE`, `TYPESAFE_MODEL`, `TYPESAFE_NOISE_THRESHOLD`, the `TYPESAFE_*` settings in `config.py`) for low-latency System One (`jev-latest`) noise/category/impact decisions before the LLM call (`enrich_change` in `services/ai_summary.py`). `services/context_dev.py` is an optional fetch-failover and structured-enrichment client (`CONTEXT_DEV_API_KEY`, `context_dev_api_key` in `config.py`); `fetch_page_with_provider_fallback`/`fetch_product_price_with_provider` in `workers/checks.py` use it for `page_content` failover and price extraction. Other optional config names are `CLOUDFLARE_ACCOUNT_ID` and `SENTRY_DSN`; set them via the environment, never in this document.
* **Quotas/plans** (`services/usage.py`, `services/plans.py`): daily check/notification/storage/AI-token counters per workspace, gated by plan.
* **Crypto purpose separation** (`services/crypto.py`): Fernet keys, share-link/invite tokens, and API-key hashes are each derived from `SECRET_KEY` via HKDF with distinct purpose labels; `v2` formats keep verifying legacy `v1`/plaintext schemes for backward compatibility (no data migration required).
* **ReDoS/size caps**: `must_match`/`must_not_match` regexes and CSS selectors are validated and capped at the schema layer (pattern count, length) and enforced again at runtime in `extract.py`/`_bounded_search` in `conditional.py`. Each window gets a 50 ms timeout; long pages are matched in head and tail windows with a `$` re-check against the real end of the text. Oversized, invalid or timed-out patterns suppress with a reason (fail-closed). `ChangeEvent.change_category` (`entities.py`) records the enrichment category.
* **Lease + reaper**: scheduler claims monitors with a 60s lease; `run_reaper` recovers stuck runs so HA scheduler/workers don't double-run.
* **Branding pipeline**: `assets/web-observer.svg` backs the documentation header; `frontend/src/app/icon.svg` and `apple-icon.svg` are Next.js metadata routes (generates `/icon.svg`, `/manifest.webmanifest`). `LogoIcon` is inline SVG (not `<img>`) so it inherits CSS-variable theming and scales via its `size` prop (`shell.tsx` passes `iconSize={32}`). OG image `opengraph-image.svg` (1200×630) is served from `src/app` and referenced in `layout.tsx`.
