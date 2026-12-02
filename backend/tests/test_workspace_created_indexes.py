"""The workspace-scoped inbox/run-log indexes exist in both the ORM and Alembic."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from app.models.entities import (
    ApiKey,
    AuditLog,
    ChangeEvent,
    MonitorRun,
    NotificationDelivery,
    NotificationOutbox,
    ShareLink,
    WorkspaceInvite,
)

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic/versions/017_workspace_created_indexes.py"
)
_MIGRATION_025 = (
    Path(__file__).resolve().parents[1] / "alembic/versions/025_fk_and_created_at_indexes.py"
)


def _index_columns(table, name: str) -> list[str] | None:
    for index in table.indexes:
        if index.name == name:
            return [col.name for col in index.columns]
    return None


def test_change_events_has_workspace_created_index() -> None:
    cols = _index_columns(ChangeEvent.__table__, "ix_change_events_workspace_created")
    assert cols == ["workspace_id", "created_at"]


def test_monitor_runs_has_workspace_created_index() -> None:
    cols = _index_columns(MonitorRun.__table__, "ix_monitor_runs_workspace_created")
    assert cols == ["workspace_id", "created_at"]


def test_migration_chains_onto_previous_head() -> None:
    spec = importlib.util.spec_from_file_location("migration_017", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "017_workspace_created_indexes"
    assert module.down_revision == "016_share_link_note"
    # alembic_version.version_num is VARCHAR(32).
    assert len(module.revision) <= 32


def test_orm_has_all_025_fk_and_created_at_indexes() -> None:
    expected = [
        (NotificationOutbox.__table__, "ix_notification_outbox_workspace_id", ["workspace_id"]),
        (NotificationOutbox.__table__, "ix_notification_outbox_channel_id", ["channel_id"]),
        (NotificationDelivery.__table__, "ix_notification_deliveries_outbox_id", ["outbox_id"]),
        (NotificationDelivery.__table__, "ix_notification_deliveries_channel_id", ["channel_id"]),
        (ApiKey.__table__, "ix_api_keys_created_by_user_id", ["created_by_user_id"]),
        (AuditLog.__table__, "ix_audit_logs_actor_user_id", ["actor_user_id"]),
        (ShareLink.__table__, "ix_share_links_created_by_user_id", ["created_by_user_id"]),
        (
            WorkspaceInvite.__table__,
            "ix_workspace_invites_created_by_user_id",
            ["created_by_user_id"],
        ),
        (MonitorRun.__table__, "ix_monitor_runs_created_at", ["created_at"]),
        (ChangeEvent.__table__, "ix_change_events_created_at", ["created_at"]),
    ]
    for table, name, cols in expected:
        assert _index_columns(table, name) == cols


def test_migration_025_chains_and_round_trips_on_sqlite() -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect, text

    spec = importlib.util.spec_from_file_location("migration_025", _MIGRATION_025)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "025_fk_and_created_at_indexes"
    assert module.down_revision == "024_api_key_role"
    assert len(module.revision) <= 32

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            for ddl in (
                "CREATE TABLE notification_outbox (id TEXT PRIMARY KEY, workspace_id TEXT, channel_id TEXT)",
                "CREATE TABLE notification_deliveries (id TEXT PRIMARY KEY, outbox_id TEXT, channel_id TEXT)",
                "CREATE TABLE api_keys (id TEXT PRIMARY KEY, created_by_user_id TEXT)",
                "CREATE TABLE audit_logs (id TEXT PRIMARY KEY, actor_user_id TEXT)",
                "CREATE TABLE share_links (id TEXT PRIMARY KEY, created_by_user_id TEXT)",
                "CREATE TABLE workspace_invites (id TEXT PRIMARY KEY, created_by_user_id TEXT)",
                "CREATE TABLE monitor_runs (id TEXT PRIMARY KEY, created_at TEXT)",
                "CREATE TABLE change_events (id TEXT PRIMARY KEY, created_at TEXT)",
            ):
                conn.execute(text(ddl))

            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                module.upgrade()

            insp = inspect(conn)
            for idx_name, table_name, cols in module._INDEXES:
                found = {ix["name"]: ix["column_names"] for ix in insp.get_indexes(table_name)}
                assert found.get(idx_name) == cols

            with Operations.context(ctx):
                module.downgrade()

            insp = inspect(conn)
            for idx_name, table_name, _cols in module._INDEXES:
                found = {ix["name"] for ix in insp.get_indexes(table_name)}
                assert idx_name not in found
    finally:
        engine.dispose()
