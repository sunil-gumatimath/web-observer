# GitHub OAuth Authentication Guide

Web Observer authenticates browser sessions with **GitHub OAuth 2.0** (Authorization Code + PKCE + signed `state` cookie) and stores opaque, HKDF-HMAC-hashed session tokens in Postgres (`user_sessions`).

No `NEXT_PUBLIC_*` auth keys are required. The frontend proxies `/api/v1/*` through `next.config.ts` so `HttpOnly; SameSite=Lax` cookies remain strictly first-party.

## 1. Create a GitHub OAuth App

Go to **GitHub → Settings → Developer settings → OAuth Apps → New OAuth App**.

Create separate OAuth Apps for local development and production (GitHub OAuth Apps accept one callback URL each):

- **Dev Homepage URL:** `http://localhost:3000`
- **Dev Callback URL:** `http://localhost:3000/api/v1/auth/github/callback`
- **Prod Homepage URL:** `https://app.example.com`
- **Prod Callback URL:** `https://app.example.com/api/v1/auth/github/callback`

Requested scopes: `read:user user:email` (required so the backend can fetch verified emails from `/user/emails` even when a user hides their email on `/user`).

## 2. Configure Backend Environment

Add to `backend/.env` (or your host's secret manager):

```env
GITHUB_CLIENT_ID=<your-client-id>
GITHUB_CLIENT_SECRET=<your-client-secret>
FRONTEND_URL=http://localhost:3000
# Optional explicit override (defaults to {FRONTEND_URL}/api/v1/auth/github/callback)
# GITHUB_REDIRECT_URI=http://localhost:3000/api/v1/auth/github/callback
# Optional cookie tuning
SESSION_COOKIE_NAME=wo_session
SESSION_TTL_DAYS=14
# Leave unset for auto (Secure outside development, non-Secure on local HTTP)
# SESSION_COOKIE_SECURE=
```

## 3. Configure Frontend Environment

In `frontend/.env.local`:

```env
NEXT_PUBLIC_API_BASE_URL=
API_PROXY_TARGET=http://127.0.0.1:8002
```

When `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` are unset in development (`APP_ENV=development`), the app falls back to `X-Internal-Token` dev mode. Once both GitHub variables are set, session-cookie auth activates automatically. In production (`NODE_ENV=production`), `X-Internal-Token` browser fallback is disabled unconditionally.

## 4. Run Database Migration

```bash
cd backend
alembic upgrade head
```

Revision `031_github_oauth_sessions` replaces `users.clerk_user_id` with `github_user_id`, `github_login`, and `avatar_url`, and adds the `user_sessions` table. Existing `users` rows are automatically linked the first time their owner signs in with a matching **verified** GitHub email.

Revision `033_normalize_user_emails` lowercases stored emails so linking is case-insensitive; rows whose lowercased email would collide with another user are skipped for manual resolution. Recovery path for stranded accounts: `POST /api/v1/internal/users/relink?from_user_id=<old>&to_user_id=<new>` (internal token) moves the old account's workspace memberships to the current one, keeping the higher role on conflicts, reassigns its active `mtw_` API keys in the affected workspaces, evicts its cached rate-limit entries, and revokes the old account's sessions.

## 5. Auth Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/auth/status` | Returns `{ "github_oauth_enabled": bool }` |
| `GET` | `/api/v1/auth/github/login?next=/dashboard` | Starts OAuth with PKCE + signed `state` cookie |
| `GET` | `/api/v1/auth/github/callback` | Validates state, exchanges code, provisions user/workspace, sets `HttpOnly` cookie |
| `POST` | `/api/v1/auth/logout` | Verifies CSRF `Origin`, revokes session row, clears cookie |

## Security Notes

- Session cookies are opaque (`wos_...`), hashed with HKDF-derived HMAC-SHA256 (`v2$...`) before DB storage.
- `users` rows are linked by email **only** when GitHub confirms `verified: true`; otherwise a unique `{github_id}+{login}@users.noreply.github.com` email is used.
- `next` redirects are restricted to same-origin relative paths (rejects `//`, `\`, and control chars).
- Cookie-authenticated mutating requests (`POST`, `PUT`, `PATCH`, `DELETE`) enforce `Origin`/`Referer` allow-list checks against `CORS_ORIGINS` + `FRONTEND_URL`.
- Workspace-scoped `Authorization: Bearer mtw_...` API keys continue to work alongside browser sessions.
