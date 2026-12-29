"""Startup preflight and locked Alembic migrations for container entrypoints."""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect, pool, text

from alembic import command
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# Fixed 64-bit advisory lock ID shared across replicas during container startup.
_MIGRATION_LOCK_ID = 0x5745424F42530001
_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _alembic_config() -> Config:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
    return cfg


def run_migrations(*, settings: Settings | None = None) -> bool:
    """Apply pending Alembic migrations under a Postgres advisory lock.

    Returns ``True`` when migrations ran, or ``False`` when skipped (for example
    when an existing development database was initialized via ``create_all``
    without an ``alembic_version`` table).
    """
    cfg_settings = settings or get_settings()
    is_sqlite = (cfg_settings.database_url or "").lower().startswith("sqlite")
    if is_sqlite:
        connect_args = {}
    else:
        from app.db import _connect_args

        connect_args = _connect_args(cfg_settings.database_url)
    engine = create_engine(
        cfg_settings.database_url,
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    try:
        with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": _MIGRATION_LOCK_ID},
                )
            tables = set(inspect(conn).get_table_names())
            is_dev_or_test = cfg_settings.is_development or cfg_settings.app_env in (
                "test",
                "testing",
            )
            if is_dev_or_test and "monitors" in tables and "alembic_version" not in tables:
                logger.info("skipping alembic upgrade for create_all dev/test database")
                return False

            alembic_cfg = _alembic_config()
            alembic_cfg.attributes["connection"] = conn
            command.upgrade(alembic_cfg, "head")
            return True
    finally:
        engine.dispose()


def _redact_url_credentials(message: str) -> str:
    redacted = re.sub(r"://[^/@\s]+@", "://***@", message)
    return re.sub(r"(?i)\b(password\s*=\s*)(?:'[^']*'|\"[^\"]*\"|\S+)", r"\1***", redacted)


def main() -> int:
    try:
        settings = get_settings()
    except Exception as exc:  # noqa: BLE001
        logging.basicConfig(level=logging.INFO)
        print(
            f"ERROR: backend configuration invalid: {_redact_url_credentials(str(exc))}\n"
            "Hint: mount or create backend/.env from .env.example, or set "
            "APP_ENV, SECRET_KEY, INTERNAL_API_TOKEN, and DATABASE_URL.",
            file=sys.stderr,
        )
        return 1
    logging.basicConfig(level=settings.log_level)

    skip = os.environ.get("WEB_OBSERVER_SKIP_MIGRATIONS", "").strip().lower()
    if skip in ("1", "true", "yes"):
        logger.info("WEB_OBSERVER_SKIP_MIGRATIONS enabled; skipping alembic upgrade head")
        return 0

    try:
        ran = run_migrations(settings=settings)
    except Exception as exc:  # noqa: BLE001
        print(
            f"ERROR: database preflight/migration failed ({type(exc).__name__}): "
            f"{_redact_url_credentials(str(exc))}\n"
            "Hint: verify DATABASE_URL in backend/.env or environment and database reachability.",
            file=sys.stderr,
        )
        return 1

    if ran:
        logger.info("alembic upgrade head complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
