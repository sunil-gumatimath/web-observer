"""CLI / loop: enqueue digests for due workspaces.

Usage:
  python -m app.digest_job          # single pass
  python -m app.digest_job --loop   # poll periodically
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading

from app.config import get_settings
from app.db import SessionLocal
from app.models import Workspace
from app.services.digest import due_digest_workspaces, enqueue_workspace_digest
from app.workers.broker import redis_broker  # noqa: F401
from app.workers.notifications import deliver_outbox_message

settings = get_settings()
logging.basicConfig(level=settings.log_level)
logger = logging.getLogger("digest_job")


def run_once() -> int:
    sent = 0
    with SessionLocal() as db:
        # Extract plain tuples before per-workspace commits/rollbacks expire ORM instances.
        due_items = [
            (ws.id, period_key, since) for ws, period_key, since in due_digest_workspaces(db)
        ]
        for ws_id, period_key, since in due_items:
            try:
                ws = db.get(Workspace, ws_id)
                if ws is None:
                    continue
                ids = enqueue_workspace_digest(db, ws, since=since, period_key=period_key)
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.exception(
                    "digest_workspace_failed workspace=%s period=%s", ws_id, period_key
                )
                continue
            for oid in ids:
                try:
                    deliver_outbox_message.send(str(oid))
                    sent += 1
                except Exception:  # noqa: BLE001
                    logger.exception("digest_enqueue_failed outbox_id=%s workspace=%s", oid, ws_id)
            if ids:
                logger.info(
                    "digest_enqueued workspace=%s period=%s n=%s", ws_id, period_key, len(ids)
                )
    return sent


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    if not args.loop:
        n = run_once()
        logger.info("done outbox=%s", n)
        return
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    logger.info("digest_loop_started poll=%s", settings.digest_poll_seconds)
    while not stop_event.is_set():
        try:
            run_once()
        except Exception:  # noqa: BLE001
            logger.exception("digest_loop_error")
        stop_event.wait(settings.digest_poll_seconds)


if __name__ == "__main__":
    main()
