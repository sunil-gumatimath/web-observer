#!/usr/bin/env bash
# Container entrypoint: verify volume writability for the unprivileged runtime
# user (UID 10001), validate backend config + run locked Alembic migrations,
# then hand over to supervisord.
set -euo pipefail

mkdir -p /data /app/backend/data/snapshots
for dir in /data /app/backend/data/snapshots; do
    if [ ! -w "$dir" ]; then
        echo "ERROR: $dir is not writable by $(id). If upgrading from a root-run volume, run: chown -R 10001:10001 $dir" >&2
        exit 1
    fi
done

(cd /app/backend && python -m app.migrate)

exec /usr/bin/supervisord -n -c /etc/supervisor/web-observer.conf
