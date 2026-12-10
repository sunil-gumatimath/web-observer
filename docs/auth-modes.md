<p align="center">
  <img src="../../assets/web-observer.svg" alt="Web Observer logo" width="320" />
</p>

# Auth modes

The API accepts **three** workspace credentials. The frontend uses the first two
depending on whether Clerk is configured; the third is for scripts and
integrations. Share and invite links use public token routes, not workspace
credentials.

| Mode | Credential | Header | Who uses it |
|------|-----------|--------|-------------|
| **Dev (internal token)** | `INTERNAL_API_TOKEN` | `X-Internal-Token: <token>` | Local development without Clerk. Grants **owner-equivalent** access. |
| **Clerk** | Clerk session JWT | `Authorization: Bearer <jwt>` | The web UI when Clerk keys are configured. |
| **API key** | `mtw_...` | `Authorization: Bearer mtw_...` | Scripts, n8n, Zapier, CI. Scoped to one workspace. |

The frontend picks its mode automatically:

| Mode | When | Frontend | Backend |
|------|------|----------|---------|
| **Dev** | `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY` is empty | `X-Internal-Token` | Accepts internal token |
| **Clerk** | Keys configured | `Authorization: Bearer <session JWT>` | Verifies JWT via JWKS; auto-provisions user + workspace |

`frontend/.env.example` ships a `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY` placeholder. Copying it into `frontend/.env.local` without clearing the value makes `config.clerkEnabled` and `config.useClerkAuth` true, so the frontend selects Clerk even in dev mode. To use the internal token, leave that variable empty.

With Clerk enabled, the UI **does not** fall back to the internal token (avoids wrong workspace / 404s). App routes are gated by `RequireAuth` (sign-in required).

Public share and invite links are separate token surfaces. Their tokens travel in the URL path and are checked against stored token hashes in `backend/app/routers/sharing.py`, with no workspace credential required. The UI pages are `frontend/src/app/share/[token]/page.tsx` and `frontend/src/app/invite/[token]/page.tsx`. Invite preview and share views are public; invite redemption requires a signed-in principal.

> `NEXT_PUBLIC_INTERNAL_API_TOKEN` is bundled into the browser, so it is
> visible to anyone who can load the page. It is a **development-only** shared
> secret. In a production build the frontend forces Clerk auth and the token
> is not used. Never point a public deployment at the internal-token mode.

## Clerk dashboard

1. Create an application at [clerk.com](https://clerk.com).  
2. Copy **Publishable key** and **Secret key**.  
3. Note Frontend API URL / issuer (e.g. `https://verb-noun-00.clerk.accounts.dev`).  
4. JWKS URL: `https://<same-host>/.well-known/jwks.json`.

## Frontend env (`frontend/.env.local`)

```env
# Port must match the running API
NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8002
NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_...
CLERK_SECRET_KEY=sk_test_...
NEXT_PUBLIC_CLERK_SIGN_IN_URL=/sign-in
NEXT_PUBLIC_CLERK_SIGN_UP_URL=/sign-up
```

## Backend env (`backend/.env`)

```env
CLERK_JWKS_URL=https://verb-noun-00.clerk.accounts.dev/.well-known/jwks.json
CLERK_ISSUER=https://verb-noun-00.clerk.accounts.dev
# Optional hardening: expected JWT audience (see guides/clerk.md)
CLERK_AUDIENCE=
INTERNAL_API_TOKEN=dev-internal-token
```

The backend does not read `CLERK_SECRET_KEY` (no such Settings field; unknown env vars are ignored there — the secret key is a frontend-server concern). JWT verification uses the JWKS URL and issuer; when `CLERK_AUDIENCE` is set a token must present a matching `aud`, and a token carrying any `aud` while it is unset is rejected.

Restart API after changing env.

## Flow (Clerk)

1. User signs in via Clerk (`/sign-in`).  
2. Client pages under `(app)/` wait for Clerk session (`RequireAuth`).  
3. Browser calls API with Bearer session token (`api.ts` + token bridge).  
4. FastAPI verifies RS256 JWT, upserts `users` by `clerk_user_id`, ensures a default workspace membership via `/api/v1/me`.  

## Flow (API key)

1. Create a key in **Settings → API keys**. The raw `mtw_...` value is shown
   **once**; only a hash is stored.
2. Send it as `Authorization: Bearer mtw_...` on every request.
3. Each key acts with a workspace role (`viewer`/`member`/`admin` — never `owner`; legacy/invalid roles fail closed to `viewer`), enforced by the same `require_role` checks as signed-in users.
4. Revoke it from the same panel; revocation is immediate.

New keys are hashed with an HKDF-derived purpose key and a `v2$` scheme prefix. Previously issued API keys used an unprefixed HMAC digest keyed by `SECRET_KEY`, and those still verify. The `v1$` prefix and unsalted SHA-256 scheme belong to share and invite tokens, not API keys. See `backend/app/services/api_keys.py` and `backend/app/services/tokens.py`.

## Rate limiting

Every route is rate limited (default 60/min) against the **verified**
principal: a Clerk user, an API key, the internal token, or the caller's IP
when unauthenticated. Counter storage is Redis-backed and **fails open** to
per-process memory if Redis is unreachable, so a Redis outage cannot turn
traffic into 500s. See `backend/app/rate_limit.py`.

## Timeouts (frontend)

- Clerk `getToken()` is capped at 5s so the UI cannot hang forever.  
- API `fetch` aborts after 30s (`Failed to fetch` / timeout if API is down).  

## Related

- [docs/guides/clerk.md](guides/clerk.md): dev setup and production hardening
