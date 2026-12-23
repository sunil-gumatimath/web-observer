"""Tests for change-activity bucketing (pure helper + endpoint with stub DB)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.routers.monitors_history import _bucket_activity, change_activity


def _now():
    # Pin to midday UTC: an event 3h earlier must still be "today". Using the
    # real clock made these tests fail between 00:00 and 03:00 UTC because
    # _bucket_activity buckets by ts.date().
    return datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)


def test_buckets_every_event_oldest_first():
    now = _now()
    today = now.date()
    start_day = today - timedelta(days=13)
    rows = [
        (now - timedelta(hours=1), "pricing"),
        (now - timedelta(hours=2), "pricing"),
        (now - timedelta(hours=3), "content"),  # 3 events today, same monitor
        (now - timedelta(days=1, hours=1), None),  # yesterday, uncategorized
        (None, "pricing"),  # ignored
        (now - timedelta(days=30), "pricing"),  # out of range, ignored
    ]
    counts, per_day = _bucket_activity(rows, start_day, 14)
    assert len(counts) == 14
    assert counts[-1] == 3
    assert counts[-2] == 1
    assert sum(counts) == 4
    assert per_day[-1] == {"pricing": 2, "content": 1}
    assert per_day[-2] == {"uncategorized": 1}


def test_naive_datetimes_treated_as_utc():
    now = _now().replace(tzinfo=None)
    today = datetime.now(UTC).date()
    start_day = today - timedelta(days=6)
    counts, per_day = _bucket_activity([(now, "api")], start_day, 7)
    assert counts[-1] == 1
    assert per_day[-1] == {"api": 1}


class _StubDb:
    """Mimics Session.execute(...).all() returning unpackable row tuples."""

    def __init__(self, rows):
        self._rows = rows
        self.seen_query = None

    def execute(self, q):
        self.seen_query = str(q)
        return self

    def all(self):
        return self._rows


def _call(rows, **kwargs):
    ws_id = uuid4()

    class FakeWs:
        id = ws_id

    return change_activity(ws_id, _StubDb(rows), FakeWs(), **kwargs)  # type: ignore[arg-type]


def test_endpoint_counts_all_events_and_shapes_response():
    now = _now()
    rows = [
        (now - timedelta(hours=1), "pricing"),
        (now - timedelta(hours=2), None),
        (now - timedelta(hours=3), "pricing"),
    ]
    out = _call(rows, days=14)
    assert out.days == 14
    assert out.total == 3
    assert out.counts[-1] == 3
    assert len(out.buckets) == 14
    assert [b.count for b in out.buckets] == out.counts
    assert out.buckets[0].date == out.start_date
    assert out.buckets[-1].date == out.end_date
    # Back-compat fields intact; breakdown added.
    assert out.buckets[-1].by_category == {"pricing": 2, "uncategorized": 1}
    assert out.categories == ["pricing", "uncategorized"]


def test_endpoint_applies_noise_filter_in_sql():
    now = _now()
    out = _call([(now, "content")], days=14, include_noise=False)
    # Verify the generated SQL actually filters noise when excluded.
    db = _StubDb([(now, "content")])
    ws_id = uuid4()

    class FakeWs:
        id = ws_id

    change_activity(ws_id, db, FakeWs(), days=14, include_noise=False)  # type: ignore[arg-type]
    assert "is_noise" in db.seen_query
    db2 = _StubDb([(now, "content")])
    change_activity(ws_id, db2, FakeWs(), days=14, include_noise=True)  # type: ignore[arg-type]
    assert "is_noise" not in db2.seen_query
    assert out.total == 1


def test_change_activity_uses_utc_timezone_on_postgres_dialect():
    from types import SimpleNamespace

    from sqlalchemy.dialects import postgresql

    ws_id = uuid4()

    class _PgStubDb:
        def __init__(self) -> None:
            self.compiled_sql = ""

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, q):
            self.compiled_sql = str(q.compile(dialect=postgresql.dialect()))
            return self

        def all(self):
            return []

    db = _PgStubDb()
    change_activity(ws_id, db, SimpleNamespace(id=ws_id), days=7)  # type: ignore[arg-type]
    assert "timezone('UTC', change_events.created_at)" in db.compiled_sql


def test_change_activity_buckets_utc_boundaries_on_sqlite(monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import ChangeEvent, Monitor, Workspace
    from app.routers import monitors_history as monitors_router

    # Pin current UTC time to 2026-12-03T12:00:00Z so start_day for days=2 is 2026-12-02.
    fixed_now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(monitors_router, "datetime", _FixedDatetime)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        with factory() as db:
            ws = Workspace(name="UTC WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="UTC Monitor",
                url="https://example.com",
                mode="text",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=fixed_now,
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()

            # 2026-12-02 23:30 UTC (would shift to Dec 3 in +05:30 if local offset applied)
            # 2026-12-03 00:30 UTC (would shift to Dec 2 in -05:00 if local offset applied)
            db.add_all(
                [
                    ChangeEvent(
                        workspace_id=ws.id,
                        monitor_id=mon.id,
                        run_id=uuid4(),
                        new_snapshot_id=uuid4(),
                        previous_hash="h0",
                        new_hash="h1",
                        change_category="content",
                        is_noise=False,
                        created_at=datetime(2026, 12, 2, 23, 30, tzinfo=UTC),
                    ),
                    ChangeEvent(
                        workspace_id=ws.id,
                        monitor_id=mon.id,
                        run_id=uuid4(),
                        new_snapshot_id=uuid4(),
                        previous_hash="h1",
                        new_hash="h2",
                        change_category="pricing",
                        is_noise=False,
                        created_at=datetime(2026, 12, 3, 0, 30, tzinfo=UTC),
                    ),
                ]
            )
            db.commit()

            out = change_activity(ws.id, db, SimpleNamespace(id=ws.id), days=2)  # type: ignore[arg-type]
            assert out.start_date == "2026-12-02"
            assert out.end_date == "2026-12-03"
            assert out.counts == [1, 1]
            assert out.buckets[0].by_category == {"content": 1}
            assert out.buckets[1].by_category == {"pricing": 1}
    finally:
        engine.dispose()
