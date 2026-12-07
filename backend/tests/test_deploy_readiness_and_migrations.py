"""Tests for deployment readiness, Alembic startup migrations, and preflight (#144, #145)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app.config import Settings
from app.db import Base


def _alembic_head() -> str:
    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1
    return heads[0]


def test_ready_returns_503_outside_dev_when_unmigrated_or_stale(monkeypatch) -> None:
    from app.db import get_db

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    prod_settings = Settings(
        app_env="production",
        secret_key="prod-secret-key",
        internal_api_token="prod-internal-token",
    )
    monkeypatch.setattr(main_module, "settings", prod_settings)

    def _override_db():
        with engine.connect() as conn:
            yield SimpleNamespace(
                execute=conn.execute,
                rollback=conn.rollback,
            )

    main_module.app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(main_module.app) as client:
            # 1. Empty database: SELECT 1 succeeds, but alembic_version is missing -> 503.
            r_empty = client.get("/ready")
            assert r_empty.status_code == 503

            # 2. Stale schema revision -> 503.
            with engine.begin() as conn:
                conn.execute(
                    text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('026_stale')"))
            r_stale = client.get("/ready")
            assert r_stale.status_code == 503

            # 3. Migrated to head -> 200.
            head = _alembic_head()
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE alembic_version SET version_num = :head"),
                    {"head": head},
                )
            r_ok = client.get("/ready")
            assert r_ok.status_code == 200
            assert r_ok.json()["status"] == "ready"
    finally:
        main_module.app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_migrate_upgrades_empty_db_and_is_idempotent(tmp_path, monkeypatch) -> None:
    from app import migrate

    # Use a minimal real Alembic script directory so SQLite exercises full
    # command.upgrade + alembic_version creation without Postgres-only ALTERs.
    script_dir = tmp_path / "alembic"
    versions_dir = script_dir / "versions"
    versions_dir.mkdir(parents=True)
    (script_dir / "env.py").write_text(
        "from alembic import context\n"
        "conn = context.config.attributes['connection']\n"
        "context.configure(connection=conn, target_metadata=None)\n"
        "with context.begin_transaction():\n"
        "    context.run_migrations()\n",
        encoding="utf-8",
    )
    (versions_dir / "001_init.py").write_text(
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "revision = '001_init'\n"
        "down_revision = None\n"
        "def upgrade() -> None:\n"
        "    op.create_table('sample_items', sa.Column('id', sa.Integer(), primary_key=True))\n"
        "def downgrade() -> None:\n"
        "    op.drop_table('sample_items')\n",
        encoding="utf-8",
    )
    ini_path = tmp_path / "alembic.ini"
    ini_path.write_text("[alembic]\npath_separator = os\n", encoding="utf-8")

    def _test_cfg() -> Config:
        cfg = Config(str(ini_path))
        cfg.set_main_option("script_location", str(script_dir))
        return cfg

    monkeypatch.setattr(migrate, "_alembic_config", _test_cfg)

    db_file = tmp_path / "fresh.db"
    db_url = f"sqlite:///{db_file}"
    prod = Settings(
        app_env="production",
        database_url=db_url,
        secret_key="prod-secret-key",
        internal_api_token="prod-internal-token",
    )

    assert migrate.run_migrations(settings=prod) is True
    assert migrate.run_migrations(settings=prod) is True

    engine = create_engine(db_url)
    try:
        insp = inspect(engine)
        assert "sample_items" in insp.get_table_names()
        with engine.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert ver == "001_init"
    finally:
        engine.dispose()


@pytest.mark.integration
def test_migrate_and_ready_end_to_end_on_empty_postgres(monkeypatch) -> None:
    from app import migrate
    from app.db import get_db
    from tests.conftest import _pg_url, postgres_available

    if not postgres_available():
        pytest.skip("PostgreSQL test DB not available")

    pg_url = _pg_url()
    eng = create_engine(pg_url, pool_pre_ping=True)
    prod = Settings(
        app_env="production",
        database_url=pg_url,
        secret_key="prod-secret-key",
        internal_api_token="prod-internal-token",
    )
    monkeypatch.setattr(main_module, "settings", prod)

    def _override_db():
        with eng.connect() as conn:
            yield SimpleNamespace(execute=conn.execute, rollback=conn.rollback)

    main_module.app.dependency_overrides[get_db] = _override_db
    try:
        with eng.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))

        with TestClient(main_module.app) as client:
            assert client.get("/ready").status_code == 503
            assert migrate.run_migrations(settings=prod) is True
            assert client.get("/ready").status_code == 200
            insp = inspect(eng)
            assert "monitors" in insp.get_table_names()
            cols = {c["name"] for c in insp.get_columns("change_events")}
            assert "ai_enrichment_pending" in cols
    finally:
        main_module.app.dependency_overrides.pop(get_db, None)
        eng.dispose()


def test_migrate_skips_legacy_dev_create_all_db_without_alembic_version(tmp_path) -> None:
    from app import migrate

    db_file = tmp_path / "dev.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url)
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()

    dev = Settings(app_env="development", database_url=db_url)
    # Must not raise DuplicateTable when create_all already created tables in dev.
    assert migrate.run_migrations(settings=dev) is False


def test_migrate_acquires_postgres_advisory_lock(monkeypatch) -> None:
    from app import migrate

    executed: list[str] = []
    upgraded: list[str] = []

    class _FakeConn:
        dialect = SimpleNamespace(name="postgresql")

        def execute(self, stmt, *a, **kw):
            executed.append(str(stmt))
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    class _Ctx:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            return self._conn

        def __exit__(self, *a):
            return False

    fake_conn = _FakeConn()

    class _FakeEngine:
        dialect = SimpleNamespace(name="postgresql")

        def begin(self):
            return _Ctx(fake_conn)

        def dispose(self):
            pass

    monkeypatch.setattr(migrate, "create_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(
        migrate,
        "inspect",
        lambda _conn: SimpleNamespace(get_table_names=lambda: ["alembic_version"]),
    )
    monkeypatch.setattr(
        migrate.command,
        "upgrade",
        lambda cfg, rev: upgraded.append(rev),
    )

    prod = Settings(
        app_env="production",
        database_url="postgresql+psycopg://u:p@db.example.com/app",
        secret_key="prod-secret-key",
        internal_api_token="prod-internal-token",
    )
    assert migrate.run_migrations(settings=prod) is True
    assert any("pg_advisory_xact_lock" in sql for sql in executed)
    assert upgraded == ["head"]


def test_migrate_main_preflight_rejects_missing_secrets_outside_dev(monkeypatch, capsys) -> None:
    from app import migrate
    from app.config import get_settings

    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    get_settings.cache_clear()
    try:
        rc = migrate.main()
        captured = capsys.readouterr()
        assert rc == 1
        assert "SECRET_KEY" in captured.err
        assert ".env" in captured.err
    finally:
        get_settings.cache_clear()


def test_migrate_main_respects_skip_migrations_flag(monkeypatch) -> None:
    from app import migrate
    from app.config import get_settings

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "prod-secret-key")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "prod-internal-token")
    monkeypatch.setenv("WEB_OBSERVER_SKIP_MIGRATIONS", "true")
    called: list[bool] = []
    monkeypatch.setattr(migrate, "run_migrations", lambda **_kw: called.append(True) or True)
    get_settings.cache_clear()
    try:
        assert migrate.main() == 0
        assert called == []
    finally:
        get_settings.cache_clear()
