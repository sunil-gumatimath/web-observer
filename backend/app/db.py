from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _connect_args(database_url: str) -> dict:
    """psycopg connection kwargs shared by production and pools.

    * prepare_threshold=0 — never server-side-prepare statements. Required
      behind transaction-poolers (pgbouncer / Neon pooler, which do not
      support named prepared statements); without it transactions fail with
      "prepared statement does not exist" under load.
    * sslmode=require for non-local hosts — psycopg defaults to "prefer",
    * which silently downgrades TLS after a MITM strips it; remote databases
    * (Neon, RDS) must not be connectable in cleartext. Local URLs keep the
    * default so local development databases without TLS keep working.
    * TCP keepalives prevent NAT/serverless poolers (Neon) from silently
      dropping idle TLS sockets mid-wait (`SSL error: unexpected eof while reading`).
    """
    lowered = (database_url or "").lower()
    if lowered.startswith("sqlite"):
        return {}
    args: dict = {"connect_timeout": 10, "prepare_threshold": 0}
    host = ""
    has_sslmode = False
    try:
        from sqlalchemy.engine import make_url

        parsed = make_url(database_url or "")
        host = (parsed.host or "").lower().strip("[]")
        has_sslmode = "sslmode" in parsed.query
    except Exception:  # noqa: BLE001
        host = ""
    local_hosts = ("localhost", "127.0.0.1", "::1")

    if host not in local_hosts:
        if not has_sslmode:
            args["sslmode"] = "require"
        if lowered.startswith("postgresql"):
            args["keepalives"] = 1
            args["keepalives_idle"] = 30
            args["keepalives_interval"] = 10
            args["keepalives_count"] = 3
    return args


def _engine_kwargs(database_url: str) -> dict:
    kwargs: dict = {
        "pool_pre_ping": True,
        "pool_recycle": 180,  # Recycle connections every 3 min (Neon idle/cold resilience)
        "connect_args": _connect_args(database_url),
    }
    if not (database_url or "").lower().startswith("sqlite"):
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 20
    return kwargs


settings = get_settings()
engine = create_engine(
    settings.database_url,
    **_engine_kwargs(settings.database_url),
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, class_=Session)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
