"""Retention must keep change events (and their snapshots) on purge.

Regression test: ``purge_expired_snapshots`` used to delete ``ChangeEvent``
rows pointing at expired snapshots (``new_snapshot_id`` is NOT NULL with
ON DELETE CASCADE). Expired snapshots still referenced as ``new_snapshot``
are now kept so the event — inbox history — survives with metadata intact,
while unreferenced snapshots are still purged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeDB:
    """In-memory stand-in for a Session, dispatching on statement text."""

    def __init__(self, *, snapshots, runs, events, referenced_ids):
        self.snapshots = snapshots
        self.runs = runs
        self.events = events
        self.referenced_ids = referenced_ids
        self.deleted = []
        self.committed = False

    def scalars(self, stmt):
        s = str(stmt)
        if "FROM snapshots" in s:
            return _Scalars(self.snapshots)
        if "previous_snapshot_id = " in s:
            return _Scalars([e for e in self.events if e.previous_snapshot_id is not None])
        if "new_snapshot_id IN" in s:
            return _Scalars(list(self.referenced_ids))
        if "FROM monitor_runs" in s:
            if "snapshot_id = " in s:
                linked = {r.snapshot_id for r in self.runs}
                return _Scalars([r for r in self.runs if r.snapshot_id in linked])
            return _Scalars([])  # old-runs query: none seeded as old
        if "FROM change_events" in s:
            return _Scalars([])
        raise AssertionError(f"unexpected statement: {s[:200]}")

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.committed = True


def _settings():
    return SimpleNamespace(snapshot_retention_days=30, run_retention_days=30)


def test_purge_keeps_event_and_referenced_snapshot(monkeypatch):
    from app.services import retention

    monkeypatch.setattr(retention, "get_settings", _settings)
    monkeypatch.setattr(retention, "delete_object", lambda key: None)

    old = datetime.now(UTC) - timedelta(days=60)
    snap_referenced = SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        run_id=uuid4(),
        raw_object_key="raw-key",
        text_object_key="text-key",
        created_at=old,
    )
    snap_orphan = SimpleNamespace(
        id=uuid4(),
        monitor_id=snap_referenced.monitor_id,
        run_id=uuid4(),
        raw_object_key="raw-key-2",
        text_object_key=None,
        created_at=old,
    )
    run = SimpleNamespace(id=uuid4(), snapshot_id=snap_referenced.id)
    event = SimpleNamespace(
        id=uuid4(),
        previous_snapshot_id=None,
        new_snapshot_id=snap_referenced.id,
        diff_summary="price dropped",
        ai_summary="ai says cheaper",
        new_hash="abc123",
    )
    db = _FakeDB(
        snapshots=[snap_referenced, snap_orphan],
        runs=[run],
        events=[event],
        referenced_ids=[snap_referenced.id],
    )

    result = retention.purge_expired_snapshots(db)  # type: ignore[arg-type]

    assert db.committed is True
    # The referenced snapshot and its event survive; the orphan is purged.
    assert snap_referenced not in db.deleted
    assert snap_orphan in db.deleted
    assert event not in db.deleted
    assert event.diff_summary == "price dropped"
    assert event.ai_summary == "ai says cheaper"
    assert event.new_hash == "abc123"
    assert event.new_snapshot_id == snap_referenced.id
    assert result.snapshots_deleted == 1


def test_purge_batches_snapshots_and_runs_with_referenced_keyset_pagination(monkeypatch):
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import ChangeEvent, Monitor, MonitorRun, Snapshot, Workspace
    from app.models.entities import RunStatus
    from app.services import retention

    monkeypatch.setattr(
        retention,
        "get_settings",
        lambda: SimpleNamespace(
            snapshot_retention_days=30,
            snapshot_object_retention_days=90,
            run_retention_days=90,
            change_event_retention_days=0,
        ),
    )
    monkeypatch.setattr(retention, "_RETENTION_BATCH_SIZE", 3)
    monkeypatch.setattr(retention, "object_exists", lambda _key: False)
    deleted_keys: list[str] = []
    monkeypatch.setattr(retention, "delete_object", lambda key: deleted_keys.append(key) or True)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        now = datetime.now(UTC)
        with factory() as db:
            ws = Workspace(name="Batch WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Batch Mon",
                url="https://example.com/",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=now,
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()

            # 7 expired snapshots: indices 0, 1, 2 are pinned by ChangeEvents
            # (exactly one full batch of referenced rows that stay in DB),
            # and indices 3..6 are unreferenced.
            for i in range(7):
                old_ts = now - timedelta(days=100 - i)
                run = MonitorRun(
                    monitor_id=mon.id,
                    workspace_id=ws.id,
                    config_version=1,
                    idempotency_key=f"batch-run-{i}",
                    scheduled_at=old_ts,
                    created_at=old_ts,
                    status=RunStatus.SUCCEEDED.value,
                )
                db.add(run)
                db.flush()
                snap = Snapshot(
                    workspace_id=ws.id,
                    monitor_id=mon.id,
                    run_id=run.id,
                    content_hash=f"h-{i}",
                    raw_object_key=f"raw/{i}.html",
                    created_at=old_ts,
                )
                db.add(snap)
                db.flush()
                if i < 3:
                    db.add(
                        ChangeEvent(
                            workspace_id=ws.id,
                            monitor_id=mon.id,
                            run_id=run.id,
                            new_snapshot_id=snap.id,
                            new_hash=f"h-{i}",
                            created_at=old_ts,
                        )
                    )
            db.commit()

        executed_sql: list[str] = []

        def _track_sql(_conn, _cursor, statement, _params, _context, _executemany):
            executed_sql.append(statement)

        event.listen(engine, "before_cursor_execute", _track_sql)
        try:
            with factory() as db:
                result = retention.purge_expired_snapshots(db, now=now)
        finally:
            event.remove(engine, "before_cursor_execute", _track_sql)

        assert result.snapshots_deleted == 4
        # Retention preserves the latest SUCCEEDED baseline run per (monitor, config_version).
        assert result.runs_deleted == 6
        assert result.objects_deleted == 7
        assert len(deleted_keys) == 7

        snap_selects = [
            s
            for s in executed_sql
            if s.lstrip().upper().startswith("SELECT") and "FROM snapshots" in s
        ]
        run_selects = [
            s for s in executed_sql if s.lstrip().upper().startswith("SELECT MONITOR_RUNS.")
        ]
        # 7 rows with batch size 3 -> 3 queries (3 + 3 + 1), no infinite loop on referenced rows.
        assert len(snap_selects) == 3
        assert all("LIMIT" in s.upper() for s in snap_selects)
        assert len(run_selects) == 3
        assert all("LIMIT" in s.upper() for s in run_selects)
    finally:
        engine.dispose()


def test_retention_batches_s3_delete_objects_and_handles_partial_errors(monkeypatch):
    from botocore.exceptions import ClientError

    from app.services import retention, storage

    class FakeS3Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, list[str]]] = []

        def delete_objects(self, *, Bucket: str, Delete: dict) -> dict:
            keys = [obj["Key"] for obj in Delete["Objects"]]
            self.calls.append((Bucket, keys))
            errors = [
                {"Key": k, "Code": "AccessDenied", "Message": "denied"} for k in keys if "fail" in k
            ]
            deleted = [{"Key": k} for k in keys if "fail" not in k]
            return {"Deleted": deleted, "Errors": errors}

    fake_s3 = FakeS3Client()
    monkeypatch.setattr(storage, "_use_local", lambda: False)
    monkeypatch.setattr(storage, "_client", lambda: fake_s3)
    monkeypatch.setattr(
        storage,
        "_bucket_for",
        lambda key: "shot-bucket" if key.startswith("screenshots/") else "main-bucket",
    )
    monkeypatch.setattr(retention, "_RETENTION_BATCH_SIZE", 2)

    deleted = retention._delete_objects_batch(
        [
            "workspaces/1/a.html",
            "workspaces/1/b.html",
            "workspaces/1/fail.html",
            "screenshots/m1/r1.png",
        ]
    )

    assert deleted == {"workspaces/1/a.html", "workspaces/1/b.html", "screenshots/m1/r1.png"}
    assert fake_s3.calls == [
        ("main-bucket", ["workspaces/1/a.html", "workspaces/1/b.html"]),
        ("main-bucket", ["workspaces/1/fail.html"]),
        ("shot-bucket", ["screenshots/m1/r1.png"]),
    ]

    # Fallback to delete_object when S3 delete_objects raises ClientError.
    class FailingBatchClient:
        def delete_objects(self, **_kwargs):
            raise ClientError(
                {"Error": {"Code": "NotImplemented", "Message": "no"}}, "DeleteObjects"
            )

    monkeypatch.setattr(storage, "_client", lambda: FailingBatchClient())
    fallback_calls: list[str] = []
    monkeypatch.setattr(storage, "delete_object", lambda key: fallback_calls.append(key) or True)
    monkeypatch.setattr(retention, "delete_object", storage.delete_object)

    deleted_fb = retention._delete_objects_batch(["workspaces/1/c.html"])
    assert deleted_fb == {"workspaces/1/c.html"}
    assert fallback_calls == ["workspaces/1/c.html"]


def test_purge_keeps_snapshot_rows_when_object_delete_fails(monkeypatch):
    """A failed storage delete must not drop the row that points at the object.

    Deleting the row anyway would orphan the object in the bucket with nothing
    left to find it by, so the snapshot (and its keys) survive the purge pass and
    are retried next time.
    """

    from app.services import retention

    monkeypatch.setattr(retention, "get_settings", _settings)
    monkeypatch.setattr(retention, "delete_object", lambda _key: False)

    old = datetime.now(UTC) - timedelta(days=60)
    snap = SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        run_id=uuid4(),
        raw_object_key="raw-key-fail",
        text_object_key="text-key-fail",
        created_at=old,
    )
    db = _FakeDB(snapshots=[snap], runs=[], events=[], referenced_ids=[])

    result = retention.purge_expired_snapshots(db)  # type: ignore[arg-type]

    assert snap not in db.deleted
    assert result.snapshots_deleted == 0
    assert result.objects_deleted == 0
