# Auth Modes

Web Observer supports three authentication mechanisms: two for the web UI
depending on whether GitHub OAuth is configured; the third is for scripts and
integrations.

## Modes

| Mode | Credential | Header / Cookie | Notes |
|---|---|---|---|
| **Internal token (break-glass)** | `INTERNAL_API_TOKEN` | `X-Internal-Token: <token>` | Owner-equivalent in **every** environment, including production: it bypasses workspace membership and plan caps. Server-side only (admin, seed, tools); the browser uses it only in development when GitHub OAuth is not configured. |
| **GitHub OAuth** | Opaque DB-backed session | `wo_session` (`HttpOnly; SameSite=Lax` cookie) | The web UI when `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` are set (and always in production). |
| **API key** | Workspace-scoped `mtw_...` key | `Authorization: Bearer mtw_...` | Programmatic API access scoped to one workspace and role (`viewer` / `member` / `admin`). |

### API-key restrictions

To prevent privilege escalation from a leaked key:

- Creating workspace **invites** (`POST /api/v1/workspaces/{id}/invites`) and minting new **API keys** (`POST /api/v1/workspaces/{id}/api-keys`) require a human session (`require_human_principal`).
- Listing webhooks never returns webhook secrets (`secret: null`).
- Within their single workspace, `admin`-scoped API keys may still revoke keys, create/delete share links, and manage webhooks/members.

## How the frontend selects the mode

| Build / Env | Backend OAuth status | Frontend sends | Backend expects |
|---|---|---|---|
| **Dev** | `github_oauth_enabled: false` | `X-Internal-Token` | Accepts internal token |
| **Dev** | `github_oauth_enabled: true` | `wo_session` cookie (`credentials: "include"`) | Verifies hashed DB session |
| **Production** | Always enforced | `wo_session` cookie (`credentials: "include"`) | Verifies hashed DB session (never internal token) |

> **Docker:** Because the container builds Next.js with `NODE_ENV=production`,
> `X-Internal-Token` browser fallback is disabled unconditionally. Configure
> `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` in `backend/.env` for sign-in.

## GitHub OAuth environment

See [docs/guides/github-oauth.md](guides/github-oauth.md) for OAuth App setup,
environment variables, and security notes.

## Flow (GitHub OAuth)

1. User clicks **Continue with GitHub** on `/sign-in` → `GET /api/v1/auth/github/login?next=...`.
2. Backend sets a signed `HttpOnly` state/PKCE cookie and redirects to GitHub (`read:user user:email`).
3. GitHub redirects back to `/api/v1/auth/github/callback` (proxied through Next.js).
4. Backend verifies `state`, exchanges the code with PKCE, selects a **verified** email (else `users.noreply.github.com`), upserts `users` + default workspace, inserts a hashed row in `user_sessions`, sets `wo_session`, and redirects to `next`.
5. Cookie-authenticated mutating requests verify `Origin`/`Referer` against `CORS_ORIGINS` + `FRONTEND_URL`.
6. Rate limiting keys on the verified principal (`user:<id>`, `apikey:<workspace_id>`, `internal:local`, or client IP).

## Related docs

- [docs/guides/github-oauth.md](guides/github-oauth.md): GitHub OAuth App setup and security notes
- [docs/local-dev.md](local-dev.md): running the stack locally
