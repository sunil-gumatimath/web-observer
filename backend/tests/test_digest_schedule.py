"""Digest scheduling: catch-up window after a missed hour, and stable period keys."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.services.digest import DIGEST_CATCHUP_HOURS, due_digest_workspaces


def _db(*workspaces):
    class _Scalars:
        def all(self):
            return list(workspaces)

    class _DB:
        def scalars(self, _stmt):
            return _Scalars()

    return _DB()


def _ws(cadence: str = "daily", hour: int = 14):
    return SimpleNamespace(id=uuid.uuid4(), digest_cadence=cadence, digest_hour_utc=hour)


def test_due_at_the_scheduled_hour() -> None:
    ws = _ws(hour=14)
    due = due_digest_workspaces(_db(ws), now=datetime(2026, 11, 25, 14, 5, tzinfo=UTC))
    assert [(w, key) for w, key, _ in due] == [(ws, "daily:20261125")]


def test_still_due_after_the_hour_when_the_job_was_down() -> None:
    ws = _ws(hour=14)
    now = datetime(2026, 11, 25, 14, 0, tzinfo=UTC) + timedelta(hours=DIGEST_CATCHUP_HOURS - 1)
    assert len(due_digest_workspaces(_db(ws), now=now)) == 1


def test_not_due_once_the_catchup_window_has_passed() -> None:
    ws = _ws(hour=14)
    now = datetime(2026, 11, 25, 14, 0, tzinfo=UTC) + timedelta(hours=DIGEST_CATCHUP_HOURS)
    assert due_digest_workspaces(_db(ws), now=now) == []


def test_not_due_before_the_scheduled_hour() -> None:
    ws = _ws(hour=14)
    assert due_digest_workspaces(_db(ws), now=datetime(2026, 11, 25, 13, 55, tzinfo=UTC)) == []


def test_period_key_is_stable_across_every_pass_in_the_window() -> None:
    ws = _ws(hour=14)
    keys = {
        key
        for minute in (0, 5, 55, 120, 300)
        for _, key, _ in due_digest_workspaces(
            _db(ws), now=datetime(2026, 11, 25, 14, 0, tzinfo=UTC) + timedelta(minutes=minute)
        )
    }
    assert keys == {"daily:20261125"}


def test_window_crossing_midnight_keeps_the_scheduled_day() -> None:
    ws = _ws(hour=23)
    due = due_digest_workspaces(_db(ws), now=datetime(2026, 11, 26, 2, 0, tzinfo=UTC))
    assert [key for _, key, _ in due] == ["daily:20261125"]


def test_since_is_anchored_to_the_scheduled_time() -> None:
    ws = _ws(hour=14)
    due = due_digest_workspaces(_db(ws), now=datetime(2026, 11, 25, 16, 30, tzinfo=UTC))
    assert len(due) == 1
    assert due[0][2] == datetime(2026, 11, 24, 14, 0, tzinfo=UTC)


def test_weekly_only_on_monday_and_catches_up() -> None:
    ws = _ws(cadence="weekly", hour=14)
    monday = datetime(2026, 11, 23, 16, 0, tzinfo=UTC)  # 2026-11-23 is a Monday
    tuesday = datetime(2026, 11, 24, 14, 5, tzinfo=UTC)
    assert len(due_digest_workspaces(_db(ws), now=monday)) == 1
    assert due_digest_workspaces(_db(ws), now=tuesday) == []


def test_hour_zero_is_still_honoured() -> None:
    ws = _ws(hour=0)
    assert len(due_digest_workspaces(_db(ws), now=datetime(2026, 11, 25, 0, 5, tzinfo=UTC))) == 1
    assert due_digest_workspaces(_db(ws), now=datetime(2026, 11, 25, 14, 5, tzinfo=UTC)) == []


def test_build_digest_body_batch_loads_monitors_without_n_plus_one(monkeypatch) -> None:
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import ChangeEvent, Monitor, Snapshot, Workspace
    from app.services import digest

    monkeypatch.setattr(digest, "generate_ai_digest_summary", lambda _ws, _bullets: None)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        now = datetime(2026, 11, 25, 14, 0, tzinfo=UTC)
        with factory() as db:
            ws = Workspace(name="Digest WS")
            db.add(ws)
            db.flush()
            ws_id = ws.id

            monitors = [
                Monitor(
                    workspace_id=ws.id,
                    name=f"Monitor {i}",
                    url=f"https://example.com/{i}",
                    mode="page_content",
                    schedule_interval_minutes=60,
                    timezone="UTC",
                    next_run_at=now,
                    enabled=True,
                    config_version=1,
                )
                for i in range(4)
            ]
            db.add_all(monitors)
            db.flush()

            # Create 6 events across the 4 monitors (2 monitors appear twice).
            for idx in range(6):
                mon = monitors[idx % len(monitors)]
                snap = Snapshot(
                    workspace_id=ws.id,
                    monitor_id=mon.id,
                    content_hash=f"h-{idx}",
                )
                db.add(snap)
                db.flush()
                db.add(
                    ChangeEvent(
                        workspace_id=ws.id,
                        monitor_id=mon.id,
                        new_snapshot_id=snap.id,
                        new_hash=f"h-{idx}",
                        diff_summary=f"change {idx}",
                        change_category="pricing",
                        is_noise=False,
                        created_at=now - timedelta(minutes=idx),
                    )
                )
            db.commit()

        executed_sql: list[str] = []

        def _track_sql(_conn, _cursor, statement, _params, _context, _executemany):
            executed_sql.append(statement)

        event.listen(engine, "before_cursor_execute", _track_sql)
        try:
            with factory() as db:
                ws_row = db.get(Workspace, ws_id)
                assert ws_row is not None
                executed_sql.clear()
                body, count = digest.build_digest_body(db, ws_row, since=now - timedelta(days=1))
        finally:
            event.remove(engine, "before_cursor_execute", _track_sql)

        assert count == 6
        for i in range(4):
            assert f"Monitor {i}" in body
        # Exactly 2 SELECT queries: 1 for ChangeEvent, 1 batched IN query for Monitor.
        selects = [sql for sql in executed_sql if sql.lstrip().upper().startswith("SELECT")]
        assert len(selects) == 2
        assert "FROM change_events" in selects[0]
        assert "FROM monitors" in selects[1]
        assert " IN (" in selects[1]
    finally:
        engine.dispose()


def test_build_digest_body_bounds_window_and_notes_truncation(monkeypatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import ChangeEvent, Monitor, Snapshot, Workspace
    from app.services import digest

    monkeypatch.setattr(digest, "generate_ai_digest_summary", lambda _ws, _bullets: None)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        scheduled = datetime(2026, 11, 25, 14, 0, tzinfo=UTC)
        since = scheduled - timedelta(days=1)
        with factory() as db:
            ws = Workspace(name="Window WS", digest_cadence="daily", digest_hour_utc=14)
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Tracked",
                url="https://example.com",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=scheduled,
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()

            # 101 in-window events plus 1 event created after `scheduled`.
            for idx in range(102):
                snap = Snapshot(workspace_id=ws.id, monitor_id=mon.id, content_hash=f"hw-{idx}")
                db.add(snap)
                db.flush()
                created_at = (
                    scheduled + timedelta(minutes=5)
                    if idx == 101
                    else scheduled - timedelta(minutes=idx + 1)
                )
                db.add(
                    ChangeEvent(
                        workspace_id=ws.id,
                        monitor_id=mon.id,
                        new_snapshot_id=snap.id,
                        new_hash=f"hw-{idx}",
                        diff_summary="post-schedule-leak" if idx == 101 else f"in-window-{idx}",
                        change_category="pricing",
                        is_noise=False,
                        created_at=created_at,
                    )
                )
            db.commit()

            body, count = digest.build_digest_body(db, ws, since=since, until=scheduled)
            assert count == 100
            assert "post-schedule-leak" not in body
            assert "in-window-0" in body
            notice_idx = body.lower().index("showing latest 100")
            bullet_idx = body.index("in-window-0")
            assert notice_idx < bullet_idx
    finally:
        engine.dispose()


def test_enqueue_workspace_digest_excludes_post_schedule_events(monkeypatch) -> None:
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import (
        ChangeEvent,
        Monitor,
        NotificationChannel,
        NotificationOutbox,
        Snapshot,
        Workspace,
    )
    from app.services import digest

    monkeypatch.setattr(digest, "generate_ai_digest_summary", lambda _ws, _bullets: None)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        scheduled = datetime(2026, 11, 25, 14, 0, tzinfo=UTC)
        since = scheduled - timedelta(days=1)
        with factory() as db:
            ws = Workspace(name="Digest Window WS", digest_cadence="daily", digest_hour_utc=14)
            db.add(ws)
            db.flush()
            ch = NotificationChannel(
                workspace_id=ws.id, type="email", address="a@example.com", enabled=True
            )
            mon = Monitor(
                workspace_id=ws.id,
                name="Tracked",
                url="https://example.com",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=scheduled,
                enabled=True,
                config_version=1,
            )
            db.add_all([ch, mon])
            db.flush()

            for label, ts in (
                ("in-period-change", scheduled - timedelta(hours=2)),
                ("after-scheduled-change", scheduled + timedelta(minutes=30)),
            ):
                snap = Snapshot(workspace_id=ws.id, monitor_id=mon.id, content_hash=label)
                db.add(snap)
                db.flush()
                db.add(
                    ChangeEvent(
                        workspace_id=ws.id,
                        monitor_id=mon.id,
                        new_snapshot_id=snap.id,
                        new_hash=label,
                        diff_summary=label,
                        change_category="other",
                        is_noise=False,
                        created_at=ts,
                    )
                )
            db.commit()

            ids = digest.enqueue_workspace_digest(db, ws, since=since, period_key="daily:20261125")
            db.commit()
            assert len(ids) == 1
            outbox = db.scalar(select(NotificationOutbox).where(NotificationOutbox.id == ids[0]))
            assert outbox is not None
            body = outbox.payload["body"]
            assert "in-period-change" in body
            assert "after-scheduled-change" not in body
    finally:
        engine.dispose()


def test_enqueue_workspace_digest_uses_period_key_cadence_over_mutated_workspace(
    monkeypatch,
) -> None:
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import (
        ChangeEvent,
        Monitor,
        NotificationChannel,
        NotificationOutbox,
        Snapshot,
        Workspace,
    )
    from app.services import digest

    monkeypatch.setattr(digest, "generate_ai_digest_summary", lambda _ws, _bullets: None)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        scheduled = datetime(2026, 11, 23, 14, 0, tzinfo=UTC)
        since = scheduled - timedelta(days=7)
        with factory() as db:
            ws = Workspace(
                name="Weekly Cadence Flip WS", digest_cadence="weekly", digest_hour_utc=14
            )
            db.add(ws)
            db.flush()
            ch = NotificationChannel(
                workspace_id=ws.id, type="email", address="a@example.com", enabled=True
            )
            mon = Monitor(
                workspace_id=ws.id,
                name="Tracked",
                url="https://example.com",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=scheduled,
                enabled=True,
                config_version=1,
            )
            db.add_all([ch, mon])
            db.flush()

            snap = Snapshot(workspace_id=ws.id, monitor_id=mon.id, content_hash="day-5")
            db.add(snap)
            db.flush()
            db.add(
                ChangeEvent(
                    workspace_id=ws.id,
                    monitor_id=mon.id,
                    new_snapshot_id=snap.id,
                    new_hash="day-5",
                    diff_summary="day-5-change",
                    change_category="other",
                    is_noise=False,
                    created_at=scheduled - timedelta(days=2),
                )
            )
            db.commit()

            # Simulate an admin switching cadence to daily after due_digest_workspaces picked weekly.
            ws.digest_cadence = "daily"
            ids = digest.enqueue_workspace_digest(db, ws, since=since, period_key="weekly:2026-W47")
            db.commit()
            assert len(ids) == 1
            outbox = db.scalar(select(NotificationOutbox).where(NotificationOutbox.id == ids[0]))
            assert outbox is not None
            assert "day-5-change" in outbox.payload["body"]
    finally:
        engine.dispose()
