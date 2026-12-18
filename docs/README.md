# Documentation

Index of Web Observer docs. Start with the root [README](../README.md) for the
project overview and getting started.

## Getting started

| Doc | Topic |
| ----- | ------- |
| [local-dev.md](./local-dev.md) | Run the stack locally + operations reference (processes, secrets, retention, metrics, service targets) |
| [In-app docs](<../frontend/src/app/(docs)/docs/page.tsx>) | Product guide served at `/docs`, linked from the app nav in `frontend/src/components/shell.tsx` |

## Guides

| Doc | Topic |
| ----- | ------- |
| [guides/github-oauth.md](./guides/github-oauth.md) | GitHub OAuth setup and security notes |
| [guides/cloudflare-free-features.md](./guides/cloudflare-free-features.md) | Cloudflare free tier integrations (R2, screenshots CDN, Tunnel, URL Scanner, Workers, Web Analytics) |
| [guides/monitoring-modes.md](./guides/monitoring-modes.md) | The 10 monitoring modes, their options and their limits |

## Reference

| Doc | Topic |
| ----- | ------- |
| [architecture.md](./architecture.md) | Component, module, ERD, and sequence diagrams |
| [auth-modes.md](./auth-modes.md) | Dev-token vs GitHub OAuth vs API-key authentication |
| [security/threat-model.md](./security/threat-model.md) | Security policy: SSRF, tenant isolation, out-of-scope rules |

## Operations

| Doc | Topic |
| ----- | ------- |
| [../scripts/docker-up.sh](../scripts/docker-up.sh) | Bash wrapper around `docker compose` that exports `NEXT_PUBLIC_*` build args (excluding `NEXT_PUBLIC_INTERNAL_API_TOKEN`) from `frontend/.env.local`, warns if GitHub OAuth credentials are unconfigured, and handles WSL `docker` group access |
| [../workers/](../workers/) | Cloudflare Workers: share-page edge cache |
