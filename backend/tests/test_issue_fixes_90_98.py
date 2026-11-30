"""Tests for verified review issues #90, #91, #92, #95, and #98."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import ChangeEvent, Monitor, MonitorRun, Snapshot, Workspace
from app.models.entities import RunStatus


def _sqlite_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


# ---------------------------------------------------------------------------
# #90 — value_history reads persisted Snapshot.parsed_value (with lazy backfill)
# ---------------------------------------------------------------------------


def test_value_history_reads_persisted_parsed_value_and_backfills_legacy(monkeypatch) -> None:
    from app.routers import monitors as monitors_router
    from app.services import conditional

    engine, factory = _sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Price WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Widget",
                url="https://example.com/item",
                mode="product_price",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()

            t0 = datetime.now(UTC) - timedelta(hours=2)
            t1 = datetime.now(UTC) - timedelta(hours=1)
            # Legacy row without parsed_value + new row with pre-parsed value.
            legacy = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                content_hash="h0",
                normalized_text="USD 19.99",
                parsed_value=None,
                created_at=t0,
            )
            modern = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                content_hash="h1",
                normalized_text="unparsable if reparsed",
                parsed_value=24.5,
                created_at=t1,
            )
            db.add_all([legacy, modern])
            db.commit()

            # First call backfills the legacy row and trusts modern.parsed_value.
            out = monitors_router.value_history(ws.id, mon.id, db, ws, limit=100)
            assert [p.value for p in out.points] == [19.99, 24.5]

            db.refresh(legacy)
            assert legacy.parsed_value == 19.99

            # Second call has zero missing rows, so parse_monitor_value must not run.
            monkeypatch.setattr(
                conditional,
                "parse_monitor_value",
                lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not re-parse")),
            )
            out2 = monitors_router.value_history(ws.id, mon.id, db, ws, limit=100)
            assert [p.value for p in out2.points] == [19.99, 24.5]
    finally:
        engine.dispose()


def test_pipeline_populates_snapshot_parsed_value(monkeypatch) -> None:
    from app.services import pipeline
    from app.services.fetcher import FetchResult

    engine, factory = _sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Pipeline Price WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="JSON Metric",
                url="https://example.com/price.json",
                mode="json_field",
                css_selector="$.price",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()
            run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"{mon.id}:1",
                scheduled_at=datetime.now(UTC),
                status=RunStatus.RUNNING.value,
            )
            db.add(run)
            db.commit()

            res = pipeline.apply_fetch_result(
                db,
                monitor=mon,
                run=run,
                result=FetchResult(
                    final_url="https://example.com/price.json",
                    status_code=200,
                    content=b'{"price": 42.75}',
                    text='{"price": 42.75}',
                    content_type="application/json",
                    latency_ms=10,
                ),
                store_raw=False,
            )
            assert res.status == RunStatus.SUCCEEDED.value
            snap = db.get(Snapshot, run.snapshot_id)
            assert snap is not None
            assert snap.parsed_value == 42.75
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #91 — Monitor.timezone is validated and honoured by scheduler grids
# ---------------------------------------------------------------------------


def test_monitor_timezone_validation() -> None:
    from app.schemas import MonitorCreate, MonitorUpdate

    with pytest.raises(ValidationError, match="unknown timezone"):
        MonitorCreate(name="Bad", url="https://example.com", timezone="Mars/Olympus")
    with pytest.raises(ValidationError, match="unknown timezone"):
        MonitorCreate(name="BadPath", url="https://example.com", timezone="../etc")
    with pytest.raises(ValidationError, match="unknown timezone"):
        MonitorUpdate(timezone="Not/A_Zone")

    ok = MonitorCreate(name="Berlin", url="https://example.com", timezone="Europe/Berlin")
    assert ok.timezone == "Europe/Berlin"


def test_scheduler_grid_uses_monitor_timezone() -> None:
    from app.scheduler import _claim_slot, _next_run_for_slot

    # 2026-11-30 10:15 UTC is 15:45 IST (+05:30) and 11:15 CET (+01:00).
    now = datetime(2026, 11, 30, 10, 15, 0, tzinfo=UTC)

    ist_slot = _claim_slot(now, 60, timezone="Asia/Kolkata")
    assert ist_slot == datetime(2026, 11, 30, 9, 30, 0, tzinfo=UTC)  # 15:00 IST
    assert _next_run_for_slot(now, 60, timezone="Asia/Kolkata") == datetime(
        2026, 11, 30, 10, 30, 0, tzinfo=UTC
    )  # 16:00 IST

    berlin_daily_slot = _claim_slot(now, 1440, timezone="Europe/Berlin")
    assert berlin_daily_slot == datetime(2026, 11, 29, 23, 0, 0, tzinfo=UTC)  # 00:00 CET
    assert _next_run_for_slot(now, 1440, timezone="Europe/Berlin") == datetime(
        2026, 11, 30, 23, 0, 0, tzinfo=UTC
    )  # next Berlin midnight

    # Malformed legacy DB timezone (raises ValueError in ZoneInfo) falls back cleanly to UTC.
    assert _claim_slot(now, 60, timezone="../etc") == _claim_slot(now, 60, timezone="UTC")


def test_scheduler_hourly_grid_distinguishes_dst_fallback_hour() -> None:
    from app.scheduler import _claim_slot, _next_run_for_slot

    # 2026-10-25 in Europe/Berlin: 02:00-03:00 occurs twice (00:xx UTC = CEST, 01:xx UTC = CET).
    first_pass = datetime(2026, 10, 25, 0, 15, 0, tzinfo=UTC)
    second_pass = datetime(2026, 10, 25, 1, 15, 0, tzinfo=UTC)

    slot1 = _claim_slot(first_pass, 60, timezone="Europe/Berlin")
    slot2 = _claim_slot(second_pass, 60, timezone="Europe/Berlin")
    assert slot1 == datetime(2026, 10, 25, 0, 0, 0, tzinfo=UTC)
    assert slot2 == datetime(2026, 10, 25, 1, 0, 0, tzinfo=UTC)
    assert slot1 != slot2
    assert _next_run_for_slot(first_pass, 60, timezone="Europe/Berlin") == slot2


# ---------------------------------------------------------------------------
# #92 — Screenshots are compressed/capped before storing
# ---------------------------------------------------------------------------


def _make_noisy_png(width: int, height: int) -> bytes:
    import os

    img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_encode_bounded_screenshot_compresses_or_rejects() -> None:
    from app.services.visual import encode_bounded_screenshot

    small_buf = io.BytesIO()
    Image.new("RGB", (100, 100), color=(20, 120, 200)).save(small_buf, format="PNG")
    small_png = small_buf.getvalue()
    kept = encode_bounded_screenshot(small_png, max_bytes=50_000)
    assert kept == (small_png, "image/png")

    noisy_png = _make_noisy_png(600, 600)
    assert len(noisy_png) > 200_000
    compressed = encode_bounded_screenshot(noisy_png, max_bytes=200_000)
    assert compressed is not None
    data, mime = compressed
    assert len(data) <= 200_000
    assert mime in ("image/webp", "image/jpeg")

    # Impossibly tight ceiling refuses to store instead of exceeding the limit.
    assert encode_bounded_screenshot(noisy_png, max_bytes=50) is None


def test_capture_alert_screenshot_skips_store_when_over_limit(monkeypatch) -> None:
    from app.services import storage, visual
    from app.workers import browser_checks

    mon_id = uuid4()
    change_id = uuid4()
    run_id = uuid4()
    change = SimpleNamespace(id=change_id, monitor_id=mon_id, run_id=run_id)
    mon = SimpleNamespace(
        id=mon_id, mode="page_content", url="https://example.com", css_selector=None
    )

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, model, _pk):
            return change if model.__name__ == "ChangeEvent" else mon

    stored: list[str] = []
    monkeypatch.setattr(browser_checks, "SessionLocal", lambda: _DB())
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *_a, **_k: visual.VisualCapture(
            png_bytes=b"fake-huge-png", ahash="0", sha256="0", width=100, height=100
        ),
    )
    monkeypatch.setattr(visual, "encode_bounded_screenshot", lambda *_a, **_k: None)
    monkeypatch.setattr(storage, "put_bytes", lambda **kw: stored.append(kw["key"]))

    browser_checks.capture_alert_screenshot.fn(str(change_id))
    assert stored == []


def test_advisory_preview_sets_max_height_while_visual_capture_defaults_unlimited(
    monkeypatch,
) -> None:
    import inspect

    from app.services import storage, visual
    from app.workers import browser_checks

    sig = inspect.signature(visual.capture_screenshot)
    assert sig.parameters["max_height_px"].default is None

    seen_heights: list[int | None] = []
    run_id = uuid4()
    mon_id = uuid4()
    run = SimpleNamespace(id=run_id, monitor_id=mon_id, status=RunStatus.SUCCEEDED.value)
    mon = SimpleNamespace(
        id=mon_id, mode="page_content", screenshots_enabled=True, url="https://example.com"
    )

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, model, _pk):
            return run if model.__name__ == "MonitorRun" else mon

    monkeypatch.setattr(browser_checks, "SessionLocal", lambda: _DB())
    monkeypatch.setattr(storage, "object_exists", lambda _k: False)
    monkeypatch.setattr(storage, "put_bytes", lambda **_k: None)
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *_a, **kw: (
            seen_heights.append(kw.get("max_height_px"))
            or visual.VisualCapture(png_bytes=b"png", ahash="0", sha256="0", width=100, height=100)
        ),
    )

    browser_checks.capture_run_screenshot.fn(str(run_id))
    assert seen_heights == [visual.MAX_SCREENSHOT_HEIGHT_PX]


# ---------------------------------------------------------------------------
# #95 — Unsuppressing a one-line AI triage summary preserves the text
# ---------------------------------------------------------------------------


def test_mark_change_noise_false_preserves_one_line_triage_summary() -> None:
    from app.routers import monitors as monitors_router
    from app.schemas import NoiseFeedbackIn

    engine, factory = _sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Triage WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Site",
                url="https://example.com",
                mode="page_content",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            db.add(mon)
            db.flush()
            snap = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                content_hash="h",
                normalized_text="hello",
            )
            db.add(snap)
            db.flush()

            one_line = ChangeEvent(
                workspace_id=ws.id,
                monitor_id=mon.id,
                new_snapshot_id=snap.id,
                new_hash="h",
                ai_summary="[AI triage] Cookie banner tweak (watched: pricing)",
                is_noise=True,
            )
            two_line = ChangeEvent(
                workspace_id=ws.id,
                monitor_id=mon.id,
                new_snapshot_id=snap.id,
                new_hash="h",
                ai_summary="[AI triage] Minor copy edit\nPrice moved from $10 to $12.",
                is_noise=True,
            )
            db.add_all([one_line, two_line])
            db.commit()

            res1 = monitors_router.mark_change_noise(
                ws.id, one_line.id, NoiseFeedbackIn(is_noise=False), db, ws
            )
            assert res1.is_noise is False
            assert res1.ai_summary == "Cookie banner tweak (watched: pricing)"

            res2 = monitors_router.mark_change_noise(
                ws.id, two_line.id, NoiseFeedbackIn(is_noise=False), db, ws
            )
            assert res2.is_noise is False
            assert res2.ai_summary == "Price moved from $10 to $12."
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #98 — Reaper loads all monitors in one query and batches outbox sends
# ---------------------------------------------------------------------------


def test_reaper_loads_50_monitors_in_one_query_and_batches_outbox(monkeypatch) -> None:
    from app.services import run_reaper
    from app.workers import notifications

    engine, factory = _sqlite_session_factory()
    sql_statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _track_sql(_conn, _cursor, statement, _params, _ctx, _many):
        sql_statements.append(statement)

    try:
        with factory() as db:
            ws = Workspace(name="Reaper WS")
            db.add(ws)
            db.flush()

            old = datetime.now(UTC) - timedelta(minutes=run_reaper.STUCK_QUEUED_MINUTES + 2)
            for idx in range(50):
                mon = Monitor(
                    workspace_id=ws.id,
                    name=f"M{idx}",
                    url=f"https://example.com/{idx}",
                    mode="page_content",
                    js_required=False,
                    schedule_interval_minutes=60,
                    timezone="UTC",
                    next_run_at=datetime.now(UTC) + timedelta(hours=1),
                    enabled=True,
                    config_version=1,
                )
                db.add(mon)
                db.flush()
                run = MonitorRun(
                    monitor_id=mon.id,
                    workspace_id=ws.id,
                    config_version=1,
                    idempotency_key=f"{mon.id}:{idx}",
                    scheduled_at=old,
                    queued_at=old,
                    status=RunStatus.QUEUED.value,
                )
                db.add(run)
            db.commit()

        send_events: list[tuple[str, str]] = []
        orig_record = run_reaper.record_run_outcome
        monkeypatch.setattr(
            run_reaper,
            "record_run_outcome",
            lambda _db, **kw: [uuid4()],
        )
        monkeypatch.setattr(
            notifications,
            "deliver_outbox_message",
            SimpleNamespace(send=lambda oid: send_events.append(("send", oid))),
        )
        assert orig_record is not None

        sql_statements.clear()
        with factory() as db:
            orig_commit = db.commit

            def _tracked_commit():
                send_events.append(("commit", ""))
                orig_commit()

            monkeypatch.setattr(db, "commit", _tracked_commit)
            reaped = run_reaper.reap_stuck_runs(db)

        assert reaped == 50
        monitor_selects = [
            s
            for s in sql_statements
            if s.lstrip().upper().startswith("SELECT") and "FROM monitors" in s
        ]
        assert len(monitor_selects) == 1

        # All 50 DB commits happen before any Redis outbox send fires.
        first_send_idx = next(i for i, (kind, _) in enumerate(send_events) if kind == "send")
        assert all(kind == "commit" for kind, _ in send_events[:first_send_idx])
        assert sum(1 for kind, _ in send_events if kind == "send") == 50
    finally:
        engine.dispose()
