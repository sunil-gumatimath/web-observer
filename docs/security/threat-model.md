<p align="center">
  <img src="../../assets/web-observer.svg" alt="Web Observer logo" width="320" />
</p>

# Threat Model: SSRF & Tenant Isolation

Status: **Approved, standing security policy.** The controls below are
shipped; the checklist at the end records their state.

Scope: public web monitoring.

This document is the authoritative statement of what Web Observer treats as a
security risk and what it refuses to do. It supersedes the Phase 0 planning
notes; where a later decision changes a rule, the rule is updated here and the
decision is recorded as an ADR.

## Assets

| Asset | Impact if compromised |
| ------- | ------------------------ |
| Workspace data (monitors, runs, diffs) | Cross-tenant leak |
| Raw HTML snapshots | Sensitive public content aggregation / abuse |
| Worker egress | Internal network access via SSRF |
| Notification channels | Spam / phishing via our mail domain |
| Credentials / secrets | Full system compromise |

## Trust boundaries

1. Browser / GitHub OAuth session cookie → API  
2. API → PostgreSQL / Redis / R2  
3. Workers → **arbitrary public internet** (highest risk)  
4. Workers → DB / R2 / Resend

## STRIDE-style risks (priority)

### 1. SSRF via user-supplied URLs (Critical)

**Threat:** Attacker points monitor URL at `169.254.169.254`, localhost, internal VPC, or DNS-rebinding target.

**Mitigations (shipped):**

- Allow only `http` / `https`  
- Reject embedded credentials in URLs  
- Reject malformed / ambiguous URLs  
- Hostname normalization only (lowercase, trailing dot stripped); no IDNA/punycode or homograph checks  
- Block loopback, private, link-local, multicast, reserved  
- Block cloud metadata endpoints  
- Validate **all** DNS results (A/AAAA)  
- Re-validate destination after **every** redirect  
- Redirect count limit  
- DNS rebinding defenses (pin resolved IP for request where possible)  
- Playwright pins Chromium to the initially validated IP and blocks cross-origin requests; pages that require third-party assets may render without those assets. In visual/preview capture mode (`allow_public_assets=True`), GET requests for public image/stylesheet/font assets may be proxied through `fetch_binary` with full SSRF validation, standard web ports only (`80`/`443`), and per-hop redirect validation before each request is sent (redirects back to the monitored origin remain allowed).
- Restrict egress network where possible  
- Same validation and pinned-IP transport for shipped webhook destinations  
- Cloudflare bot-challenge detection marks challenge pages so they are not stored as snapshots  

**Tests:** unit + integration suite for IPv4/IPv6, redirects, metadata hosts, rebinding cases.

### 2. Cross-workspace access (Critical)

**Threat:** IDOR on monitor/run/snapshot by guessing UUIDs or missing filters.

**Mitigations:**

- Every query scoped by `workspace_id` from membership  
- No reliance on security-through-obscurity of UUIDs alone  
- One deliberate exception: the public `badge.svg` status badge is unauthenticated and treats the workspace+monitor UUID pair in its URL as a capability token; it leaks only coarse status (monitoring/paused/failing/changed), cached 60s  
- Signed short-lived URLs for R2 objects  
- Owner-invite self-promotion blocked at invite creation and redemption; legacy owner invites are inert  
- Rate-limit keys derived from the verified principal only, never an unverified JWT sub  
- Tenant isolation automated tests  

### 3. XSS via stored HTML / diffs (High)

**Threat:** Malicious page content rendered unsafely in dashboard.

**Mitigations:**

- Never directly render downloaded HTML in app chrome  
- Sanitize diff output before display  
- Shipped selector preview sanitizes HTML server-side (scripts, frames, handlers removed) before inert injection; raw snapshots and assets are forced to download under CSP sandbox headers  

### 4. Resource exhaustion (High)

**Threat:** Huge responses, tight schedules, many monitors, slowloris targets.

**Mitigations:**

- Timeouts (connect, read, total)  
- Max response / decompressed size  
- Binary content-type block (image/, video/, audio/, pdf); other types pass and are sniffed after buffering  
- Per-domain concurrency and rate  
- Global worker concurrency  
- Workspace quotas (monitors, checks/day, browser checks, notifications); storage counted, not capped  
- Interactive `selector-preview` caps concurrent headless JS renders via an in-process bounded semaphore (`429 preview_busy` when saturated); Cloudflare Browser Rendering failover is disabled entirely until edge Chromium can be pinned to validated DNS addresses, so previews never touch edge browser quota  
- User-supplied regex text bounded to 200k chars (patterns to 256) with a 50 ms match budget; a timeout yields an indeterminate None  
- Min check interval  

### 5. Duplicate alerts / replay (Medium)

**Threat:** Worker retry creates duplicate change events or emails.

**Mitigations:**

- Idempotency keys on runs and outbox  
- Single DB transaction for change + outbox  
- One active run per monitor  

### 6. Abuse of monitoring as open proxy / scanner (Medium)

**Threat:** Service used to harass third parties or probe networks.

**Mitigations:**

- Public pages only  
- `robots.txt` is not consulted during fetches  
- No target-facing backoff; 401/403/429 trigger a paid-provider fallback or, after repeated failures, the generic per-domain circuit; Retry-After is honoured only for outbound webhooks  
- Automated per-domain rate limiting and circuit breaking; no owner contact or manual kill-switch path  

### 7. Secrets leakage in logs (Medium)

**Threat:** Auth headers, cookies, page secrets in logs/Sentry.

**Mitigations:**

- Never log credentials or sensitive headers  
- Redact page content from default logs  
- When configured, page/diff content leaves the host to third-party AI providers (the workspace/server LLM gateway, optional TypeSafe AI Decisions, optional Context.dev failover); treat those providers' retention/logging terms as part of your data exposure (e.g. free tiers may log prompts), and keep secrets out of monitored-page diffs sent for summarization  
- Correlation IDs only (workspace, monitor, run, etc.)  
- Slack/Discord channel destinations are redacted to `webhook://<host>` in `notification_sent` logs (their URLs carry the secret in the path); Slack `mrkdwn` escapes `&`, `<`, and `>` to block control sequences, mentions, and injected links, and triple-backtick code fences are neutralized (with `\u200b`) inside non-list diffs and Discord code blocks  
- Sentry drops credential headers and sets send_default_pii=False  
- Webhook deliveries carry HMAC signatures (X-MTW-Signature, X-MTW-Timestamp), and webhook secrets are encrypted at rest with dual-read of legacy plaintext  
- HKDF domain separation for Fernet, API-key HMAC, and token HMAC keys, with dual-read of legacy schemes  
- Fail-closed production startup guards for `SECRET_KEY` and `INTERNAL_API_TOKEN`, GitHub OAuth credentials, an `https://` `FRONTEND_URL`, `SESSION_COOKIE_SECURE`, `SESSION_TTL_DAYS` (1–90), and a same-origin `GITHUB_REDIRECT_URI`, plus a startup check that no NEXT_PUBLIC_* value equals the internal owner token  
- Custom monitor `request_headers` are encrypted at rest (`enc:v2:` HKDF Fernet), redacted from all API read/export/audit payloads (`configured_header_names` only), stripped automatically on cross-origin redirects, blocked over plain `http://` when carrying credential headers (`Authorization`, `Cookie`, `Proxy-Authorization`, `X-API-Key`, etc.), rejected on JS/non-HTTP modes, and guarded on cross-origin `PATCH` URL changes; cross-origin and `https://` → `http://` `307`/`308` redirects that would forward `POST` bodies are rejected with `redirect_blocked`  
- Changing a workspace's BYO `llm_api_base` requires re-supplying `llm_api_key` so an existing encrypted key cannot be redirected to a different endpoint; an undecryptable stored BYO key fails closed (no fallback to the server-managed key; workspace settings surface `llm_key_invalid`) until it is re-entered or removed  

Note: the gitleaks allowlist permits paths under `logs/`, `data/`, and `backend/data/`; all three are git-ignored runtime artifacts. Env files are deliberately **not** allowlisted — a staged `.env` must fail the scan.

## Out of scope (accepted residual risk)

- Multi-step interactive login / browser session automation (deferred; stateless HTTP token/header auth is supported via encrypted `request_headers`)  
- CAPTCHA / bot-defense bypass (**will not implement**)  
- Full legal clearance for every jurisdiction (document policy; user responsibility for targets)  

## Security requirements checklist

Status: **implemented**, the controls shipped in the core detection, browser,
and enterprise phases. See [docs/architecture.md](../architecture.md) for where
each control lives in code (SSRF guard, pinned fetcher, outbox idempotency,
rate limits, crypto purpose separation) and
[docs/local-dev.md](../local-dev.md) §§12–13
for the operational limits and retention rules.

- [x] SSRF suite green  
- [x] No private/metadata IP access in tests  
- [x] Workspace isolation tests green  
- [x] Diff rendering safe (no raw HTML inject)  
- [x] Secrets not in logs  
- [x] Quotas enforced at API and worker edges (storage counted, not capped)  

## Related

- [docs/architecture.md](../architecture.md), component map and security notes
- [docs/local-dev.md](../local-dev.md), quotas, retention, secrets
