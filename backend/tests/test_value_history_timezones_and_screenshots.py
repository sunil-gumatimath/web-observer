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
    from app.routers import monitors_history as monitors_router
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
                parsed_value_mode="product_price",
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


def test_value_history_does_not_reparse_unparseable_snapshots(monkeypatch) -> None:
    from app.routers import monitors_history as monitors_router
    from app.services import conditional

    engine, factory = _sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Unparseable WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Out of stock",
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
            snap = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                content_hash="h-oos",
                normalized_text="Currently out of stock",
                parsed_value=None,
                parsed_value_mode=None,
            )
            db.add(snap)
            db.commit()

            parse_calls = 0
            orig_parse = conditional.parse_monitor_value

            def _counting_parse(text: str, mode: str):
                nonlocal parse_calls
                parse_calls += 1
                return orig_parse(text, mode)

            monkeypatch.setattr(conditional, "parse_monitor_value", _counting_parse)

            out1 = monitors_router.value_history(ws.id, mon.id, db, ws, limit=100)
            out2 = monitors_router.value_history(ws.id, mon.id, db, ws, limit=100)
            assert out1.points == []
            assert out2.points == []
            assert parse_calls == 1
            db.refresh(snap)
            assert snap.parsed_value is None
            assert snap.parsed_value_mode == "product_price"
    finally:
        engine.dispose()


def test_value_history_reparses_when_monitor_switches_value_mode() -> None:
    from app.routers import monitors_history as monitors_router

    engine, factory = _sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Mode Switch WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="Switchable",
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
            # Previously cached as NULL under json_field, and a bare number under json_field
            # that should be re-parsed when switching modes.
            snap_null_json = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                content_hash="h1",
                normalized_text="USD 12.50",
                parsed_value=None,
                parsed_value_mode="json_field",
                created_at=datetime.now(UTC) - timedelta(minutes=2),
            )
            snap_num_json = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon.id,
                content_hash="h2",
                normalized_text="USD 19.00",
                parsed_value=999.0,
                parsed_value_mode="json_field",
                created_at=datetime.now(UTC) - timedelta(minutes=1),
            )
            db.add_all([snap_null_json, snap_num_json])
            db.commit()

            out = monitors_router.value_history(ws.id, mon.id, db, ws, limit=100)
            assert [p.value for p in out.points] == [12.5, 19.0]
            db.refresh(snap_null_json)
            db.refresh(snap_num_json)
            assert snap_null_json.parsed_value_mode == "product_price"
            assert snap_num_json.parsed_value == 19.0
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


def test_scheduler_non_dividing_subdaily_interval_clamps_to_local_midnight() -> None:
    from app.scheduler import _claim_slot, _next_run_for_slot

    # 2026-11-30 20:30 UTC = 21:30 CET (+01:00); 420-min (7h) slot is 21:00 CET.
    # Without clamping to local midnight, 21:00 + 7h = 04:00 next day, which
    # misses the 00:00 CET midnight reset in _claim_slot.
    now = datetime(2026, 11, 30, 20, 30, 0, tzinfo=UTC)
    slot = _claim_slot(now, 420, timezone="Europe/Berlin")
    assert slot == datetime(2026, 11, 30, 20, 0, 0, tzinfo=UTC)  # 21:00 CET
    assert _next_run_for_slot(now, 420, timezone="Europe/Berlin") == datetime(
        2026, 11, 30, 23, 0, 0, tzinfo=UTC
    )  # 00:00 CET next day


def test_scheduler_multiday_slot_uses_boundary_dst_offset() -> None:
    from app.scheduler import _claim_slot

    # 2026-03-29 is the Europe/Berlin spring-forward day (01:00 UTC transition).
    # Claims before and after 01:00 UTC on the same 2-day bucket must resolve to
    # the exact same UTC slot using the boundary date's offset.
    before_transition = datetime(2026, 3, 29, 0, 30, 0, tzinfo=UTC)
    after_transition = datetime(2026, 3, 29, 12, 0, 0, tzinfo=UTC)
    assert _claim_slot(before_transition, 2880, timezone="Europe/Berlin") == _claim_slot(
        after_transition, 2880, timezone="Europe/Berlin"
    )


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
    encode_calls: list[int] = []
    monkeypatch.setattr(browser_checks, "SessionLocal", lambda: _DB())
    monkeypatch.setattr(
        visual,
        "capture_screenshot",
        lambda *_a, **_k: visual.VisualCapture(
            png_bytes=b"fake-huge-png", ahash="0", sha256="0", width=100, height=100
        ),
    )
    monkeypatch.setattr(
        visual,
        "encode_bounded_screenshot",
        lambda data, **_k: encode_calls.append(len(data)) and None,
    )
    monkeypatch.setattr(storage, "put_bytes", lambda **kw: stored.append(kw["key"]))

    browser_checks.capture_alert_screenshot.fn(str(change_id))
    assert encode_calls == [len(b"fake-huge-png")]
    assert stored == []


def test_encode_bounded_screenshot_falls_back_to_jpeg_when_webp_fails(monkeypatch) -> None:
    from app.services.visual import encode_bounded_screenshot

    noisy_png = _make_noisy_png(400, 400)
    orig_save = Image.Image.save

    def _fail_webp_save(self, fp, format=None, **kwargs):
        if format == "WEBP":
            raise ValueError("WebP max dimension exceeded")
        return orig_save(self, fp, format=format, **kwargs)

    monkeypatch.setattr(Image.Image, "save", _fail_webp_save)

    res = encode_bounded_screenshot(noisy_png, max_bytes=len(noisy_png) - 1)
    assert res is not None
    data, mime = res
    assert mime == "image/jpeg"
    assert len(data) <= len(noisy_png) - 1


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
    from app.routers import monitors_history as monitors_router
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


def test_reaper_sends_already_committed_outbox_if_later_run_raises(monkeypatch) -> None:
    from app.services import run_reaper
    from app.workers import notifications

    old = datetime.now(UTC) - timedelta(minutes=run_reaper.STUCK_QUEUED_MINUTES + 2)
    run1 = SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        status=RunStatus.QUEUED.value,
        started_at=None,
        queued_at=old,
        idempotency_key=None,
    )
    run2 = SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        status=RunStatus.QUEUED.value,
        started_at=None,
        queued_at=old,
        idempotency_key=None,
    )
    mon = SimpleNamespace(id=run1.monitor_id, mode="page_content", js_required=False)

    class _FakeDB:
        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: [run1, run2])

        def get(self, _model, _pk):
            return mon

        def execute(self, _stmt):
            return SimpleNamespace(rowcount=1)

        def commit(self):
            return None

    oid1 = uuid4()
    calls = 0

    def _outcome(_db, **kw):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("boom on second run")
        return [oid1]

    sent: list[str] = []
    monkeypatch.setattr(run_reaper, "record_run_outcome", _outcome)
    monkeypatch.setattr(
        notifications,
        "deliver_outbox_message",
        SimpleNamespace(send=lambda oid: sent.append(oid)),
    )

    with pytest.raises(RuntimeError, match="boom on second run"):
        run_reaper.reap_stuck_runs(_FakeDB())  # type: ignore[arg-type]

    assert sent == [str(oid1)]
