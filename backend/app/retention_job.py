"""CLI / loop: purge expired snapshots, runs and change events.

Usage:
  python -m app.retention_job          # single pass
  python -m app.retention_job --loop   # poll periodically
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading

from app.config import get_settings
from app.db import SessionLocal
from app.services.retention import (
    purge_expired_delivery_logs,
    purge_expired_sessions,
    purge_expired_snapshots,
)

logging.basicConfig(level=get_settings().log_level)
logger = logging.getLogger("retention_job")

_stop_event = threading.Event()


def _handle_signal(signum: int, _frame: object) -> None:
    logger.info("shutdown_signal signum=%s", signum)
    _stop_event.set()


def run_once() -> None:
    snapshots_deleted = runs_deleted = objects_deleted = events_deleted = 0
    sessions_deleted = 0
    delivery_deleted = 0
    with SessionLocal() as db:
        try:
            result = purge_expired_snapshots(db)
            snapshots_deleted = result.snapshots_deleted
            runs_deleted = result.runs_deleted
            objects_deleted = result.objects_deleted
            events_deleted = result.events_deleted
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("retention_step_failed step=purge_expired_snapshots")
        try:
            sessions_deleted = purge_expired_sessions(db)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("retention_step_failed step=purge_expired_sessions")
        try:
            delivery_deleted = purge_expired_delivery_logs(db)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("retention_step_failed step=purge_expired_delivery_logs")
    logger.info(
        "done snapshots_deleted=%s runs_deleted=%s objects_deleted=%s events_deleted=%s sessions_deleted=%s delivery_logs_deleted=%s",
        snapshots_deleted,
        runs_deleted,
        objects_deleted,
        events_deleted,
        sessions_deleted,
        delivery_deleted,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    if not args.loop:
        run_once()
        return

    settings = get_settings()
    _stop_event.clear()
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    logger.info("retention_loop_started poll=%s", settings.retention_poll_seconds)
    while not _stop_event.is_set():
        try:
            run_once()
        except Exception:  # noqa: BLE001
            logger.exception("retention_loop_error")
        if _stop_event.wait(settings.retention_poll_seconds):
            break


if __name__ == "__main__":
    main()
