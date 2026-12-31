# syntax=docker/dockerfile:1
# Global build arg: defaults to the local `runtime-base` stage below so
# `docker build .` and `docker compose up --build` work completely standalone.
# CI overrides this with a pre-built GHCR image when the base hash already exists.
ARG RUNTIME_BASE=runtime-base
#
# Single all-in-one image for the whole Web Observer stack:
#
#   * Next.js frontend          :3000
#   * FastAPI API               :8002
#   * Dramatiq worker (http)    (background)
#   * Dramatiq worker (ai)      (background)
#   * Dramatiq worker (browser) (background)
#   * Scheduler                 (background)
#   * Digest job (--loop)       (background)
#   * Retention job (--loop)    (background)
#   * Redis                     (127.0.0.1:6379, inside the container)
#
# All nine processes are supervised by supervisord, so one `docker run` brings
# the stack up. Postgres is NOT included: DATABASE_URL in backend/.env points at
# a managed Neon database.

########## 1. Frontend build #################################################
FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS frontend-build
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./

# NEXT_PUBLIC_* values are inlined into the client bundle at build time.
# Never expose NEXT_PUBLIC_INTERNAL_API_TOKEN as a build arg — production builds
# require GitHub OAuth session cookies and must never embed an owner-equivalent token.
# Leave NEXT_PUBLIC_API_BASE_URL empty so browser requests stay same-origin via
# the Next.js rewrite in next.config.ts (required for SameSite=Lax cookies).
ARG NEXT_PUBLIC_API_BASE_URL=
ARG NEXT_PUBLIC_CF_BEACON_TOKEN=
ARG NEXT_PUBLIC_SCREENSHOT_CDN_URL=
ARG NEXT_PUBLIC_DEV_WORKSPACE_ID=
ENV NEXT_PUBLIC_API_BASE_URL=$NEXT_PUBLIC_API_BASE_URL \
    NEXT_PUBLIC_CF_BEACON_TOKEN=$NEXT_PUBLIC_CF_BEACON_TOKEN \
    NEXT_PUBLIC_SCREENSHOT_CDN_URL=$NEXT_PUBLIC_SCREENSHOT_CDN_URL \
    NEXT_PUBLIC_DEV_WORKSPACE_ID=$NEXT_PUBLIC_DEV_WORKSPACE_ID

RUN npm run build

########## 2. Frontend runtime dependencies ##################################
FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS frontend-deps
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --omit=dev

########## 3. Runtime base (slow, rarely changes) ############################
# BEGIN RUNTIME-BASE
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime-base

# Keep this block identical to the previous backend image so the expensive
# pip + Chromium layers stay cached across rebuilds.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Playwright ships its own Node binary, which links against libatomic. The slim
# image does not include it, and `playwright install --with-deps` cannot run
# before it is present. Also install supervisor, redis-server, and curl in one pass.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 redis-server supervisor curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY backend/requirements.lock ./requirements.lock
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# Chromium plus the OS libraries it needs. Versions always match the
# `playwright` wheel installed above, so no separate pinning is required.
# Install into a shared path readable by the unprivileged runtime user.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/pw-browsers

# Node.js 22 runtime for the Next.js server. Copied from the official image so
# the version matches the one that produced the build above.
COPY --from=node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 /usr/local/bin/node /usr/local/bin/node

# Chromium's OS sandbox is enabled by default. On runtimes that forbid user
# namespaces (such as some Docker Desktop configs), set
# WEB_OBSERVER_CHROMIUM_NO_SANDBOX=true explicitly.
ENV NEXT_TELEMETRY_DISABLED=1 \
    NODE_ENV=production \
    REDIS_URL=redis://127.0.0.1:6379/0 \
    WEB_OBSERVER_CHROMIUM_NO_SANDBOX=false

# Create the unprivileged runtime user before copying application files so
# COPY --chown avoids duplicating the /app layer.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home --home-dir /home/app app \
    && mkdir -p /data /app/backend/data/snapshots \
    && chown app:app /app /data /app/backend/data /app/backend/data/snapshots
# END RUNTIME-BASE

########## 4. Runtime app layers (fast, changes every PR) ####################
FROM ${RUNTIME_BASE} AS runtime

# Backend source
COPY --chown=app:app backend/ ./backend/

# Frontend runtime
WORKDIR /app/frontend
COPY --chown=app:app --from=frontend-deps /app/node_modules ./node_modules
COPY --chown=app:app --from=frontend-build /app/.next ./.next
COPY --chown=app:app --from=frontend-build /app/package.json ./package.json
COPY --chown=app:app --from=frontend-build /app/next.config.ts ./next.config.ts

# Supervision
COPY docker/supervisord.conf /etc/supervisor/web-observer.conf
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY docker/wait-for-redis.sh /usr/local/bin/wait-for-redis.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh /usr/local/bin/wait-for-redis.sh \
    && chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/wait-for-redis.sh

# Redis persistence lives here.
VOLUME ["/data"]

EXPOSE 3000 8002

USER app

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8002/ready >/dev/null \
        && curl -fsS -o /dev/null http://127.0.0.1:3000/ \
        || exit 1

CMD ["/usr/local/bin/entrypoint.sh"]
