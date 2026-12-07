"""Issues #88, #89 and #93: routing, event retention, whole-page rule windows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.models.entities import RunStatus, needs_browser


def _monitor(**kw):
    base = {"mode": "page_content", "js_required": False}
    base.update(kw)
    return SimpleNamespace(**base)


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


# ---------------------------------------------------------------------------
# #88 — the queue is derived from the mode, not from a stale js_required flag
# ---------------------------------------------------------------------------


def test_plain_http_modes_never_take_the_browser_queue():
    # A row written before the API rejected the combination still carries
    # js_required; it must not be routed to Playwright for that.
    for mode in ("site_links", "rss_feed", "readme", "security_scan", "html_meta"):
        assert needs_browser(_monitor(mode=mode, js_required=True)) is False


def test_browser_queue_follows_mode_and_flag():
    assert needs_browser(_monitor(mode="page_content", js_required=True)) is True
    assert needs_browser(_monitor(mode="visual", js_required=False)) is True
    assert needs_browser(_monitor(mode="product_price", js_required=False)) is False
    # Missing attributes must not raise (session doubles, detached rows).
    assert needs_browser(None) is False
    assert needs_browser(SimpleNamespace()) is False


def test_reaper_gives_a_stale_plain_http_browser_row_the_http_grace(monkeypatch):
    """js_required on a readme monitor must not buy the browser grace window."""
    from app.services import run_reaper

    queued_at = datetime.now(UTC) - timedelta(minutes=run_reaper.STUCK_QUEUED_MINUTES + 1)
    run = SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        status=RunStatus.QUEUED.value,
        started_at=None,
        queued_at=queued_at,
        error_code=None,
        error_message=None,
        finished_at=None,
        idempotency_key=None,
    )
    monitor = SimpleNamespace(
        id=run.monitor_id,
        mode="readme",
        js_required=True,
        consecutive_failures=0,
        consecutive_unchanged=0,
        next_run_at=None,
    )

    class _DB:
        def __init__(self):
            self.commits = 0

        def scalars(self, stmt):
            return _Scalars([run])

        def get(self, model, pk):
            return monitor

        def execute(self, stmt, *_a, **_k):
            return SimpleNamespace(rowcount=1)

        def commit(self):
            self.commits += 1

    monkeypatch.setattr(run_reaper, "record_run_outcome", lambda *a, **k: [])

    reaped = run_reaper.reap_stuck_runs(_DB())

    # Past the 2-minute HTTP cutoff, inside the 10-minute browser one: the
    # plain-HTTP mode keeps the tight window, so the run is reaped.
    assert reaped == 1
    assert run.status == RunStatus.FAILED.value


# ---------------------------------------------------------------------------
# #89 — change events are bounded, and their snapshots freed with them
# ---------------------------------------------------------------------------


def _bound_cutoff(stmt) -> datetime | None:
    """The datetime a retention DELETE binds — the cutoff it filters on."""
    from sqlalchemy.dialects import postgresql

    params = stmt.compile(dialect=postgresql.dialect()).params
    for value in params.values():
        if isinstance(value, datetime):
            return value
    return None


class _RetentionDB:
    """Session double: records bulk DELETEs and ORM deletes.

    ``execute`` counts the seeded events the statement's own bound cutoff would
    delete, so the fixture cannot report a purge the query would not perform.
    """

    def __init__(self, *, snapshots, referenced_ids, events=()):
        self.snapshots = snapshots
        self.referenced_ids = referenced_ids
        self.events = list(events)
        self.executed = []
        self.deleted = []
        self.committed = False

    def scalars(self, stmt):
        text = str(stmt)
        if "new_snapshot_id IN" in text:
            return _Scalars(list(self.referenced_ids))
        if "FROM snapshots" in text:
            return _Scalars(self.snapshots)
        if "FROM monitor_runs" in text:
            return _Scalars([])
        if "FROM change_events" in text:
            return _Scalars([e for e in self.events if e.previous_snapshot_id is not None])
        raise AssertionError(f"unexpected statement: {text[:200]}")

    def execute(self, stmt, *_a, **_k):
        self.executed.append(stmt)
        cutoff = _bound_cutoff(stmt)
        if cutoff is None:
            return SimpleNamespace(rowcount=0)
        return SimpleNamespace(rowcount=sum(1 for e in self.events if e.created_at < cutoff))

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.committed = True


def _retention_settings(**kw):
    base = {
        "snapshot_retention_days": 30,
        "snapshot_object_retention_days": 90,
        "run_retention_days": 90,
        "change_event_retention_days": 365,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _snapshot(days_old: int):
    return SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        run_id=uuid4(),
        raw_object_key="raw-key",
        text_object_key="text-key",
        created_at=datetime.now(UTC) - timedelta(days=days_old),
    )


def _event(days_old: int):
    return SimpleNamespace(
        id=uuid4(),
        created_at=datetime.now(UTC) - timedelta(days=days_old),
        previous_snapshot_id=None,
        new_snapshot_id=uuid4(),
    )


def test_change_events_are_purged_and_their_snapshots_freed(monkeypatch):
    from app.services import retention

    monkeypatch.setattr(retention, "get_settings", _retention_settings)
    monkeypatch.setattr(retention, "delete_object", lambda key: None)
    monkeypatch.setattr(retention, "object_exists", lambda key: False)

    snap = _snapshot(60)
    # The event that pinned this snapshot aged out earlier in the same pass,
    # so nothing references the snapshot any more.
    db = _RetentionDB(snapshots=[snap], referenced_ids=[], events=[_event(400)])

    result = retention.purge_expired_snapshots(db)  # type: ignore[arg-type]

    assert result.events_deleted == 1
    assert result.snapshots_deleted == 1
    assert snap in db.deleted
    assert "change_events" in str(db.executed[0])
    assert "created_at <" in str(db.executed[0])


def test_change_event_inside_the_window_is_not_deleted(monkeypatch):
    from app.services import retention

    monkeypatch.setattr(retention, "get_settings", _retention_settings)
    monkeypatch.setattr(retention, "delete_object", lambda key: None)
    monkeypatch.setattr(retention, "object_exists", lambda key: False)

    snap = _snapshot(60)
    recent = _event(30)
    db = _RetentionDB(snapshots=[snap], referenced_ids=[], events=[recent])

    result = retention.purge_expired_snapshots(db)  # type: ignore[arg-type]

    # The DELETE still runs with the cutoff from the settings, and an event
    # inside the 365-day window survives it. Counting against the bound cutoff
    # is what makes this fail if the fixture just reports a fixed row count.
    assert "change_events" in str(db.executed[0])
    assert _bound_cutoff(db.executed[0]) is not None
    assert result.events_deleted == 0
    assert result.snapshots_deleted == 1


def test_change_event_retention_zero_keeps_events_forever(monkeypatch):
    from app.services import retention

    monkeypatch.setattr(
        retention,
        "get_settings",
        lambda: _retention_settings(change_event_retention_days=0),
    )
    monkeypatch.setattr(retention, "delete_object", lambda key: None)
    monkeypatch.setattr(retention, "object_exists", lambda key: False)

    snap = _snapshot(60)
    db = _RetentionDB(snapshots=[snap], referenced_ids=[snap.id])

    result = retention.purge_expired_snapshots(db)  # type: ignore[arg-type]

    assert result.events_deleted == 0
    assert db.executed == []  # no DELETE issued at all
    assert result.snapshots_deleted == 0
    assert snap not in db.deleted  # still pinned by its change event


# ---------------------------------------------------------------------------
# #93 — rules see the whole page, not just its head
# ---------------------------------------------------------------------------


def test_regex_must_match_finds_a_marker_past_the_head_window():
    from app.services import conditional

    filler = "nav " * (conditional._MAX_REGEX_TEXT_CHARS // 4 + 200)
    new_text = f"{filler}item back in stock"
    assert len(new_text) > conditional._MAX_REGEX_TEXT_CHARS

    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_match": "back in stock"}),
        "out of stock",
        new_text,
    )

    assert (ok, reason) == (True, None)


def test_regex_must_match_still_suppresses_when_absent():
    from app.services import conditional

    filler = "nav " * (conditional._MAX_REGEX_TEXT_CHARS // 4 + 200)

    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_match": "back in stock"}),
        "out of stock",
        filler,
    )

    assert ok is False
    assert "does not match" in (reason or "")


def test_min_diff_chars_counts_an_edit_past_the_head_window():
    from app.services import conditional

    filler = "a" * (conditional._MAX_DIFF_COMPARE_CHARS + 500)

    ok, reason = conditional.should_alert(
        _monitor(alert_config={"min_diff_chars": 5}),
        f"{filler}AAA",
        f"{filler}{'B' * 30}",
    )

    # Capping first compared two identical 50k head windows and measured the
    # edit as 0 characters, so the change was suppressed.
    assert (ok, reason) == (True, None)


def test_short_page_thresholds_unchanged():
    from app.services import conditional

    # The documented same-size rewrite (price move) still counts.
    ok, _reason = conditional.should_alert(
        _monitor(alert_config={"min_diff_chars": 2}),
        "USD 19.99",
        "USD 24.99",
    )
    assert ok is True


# ---------------------------------------------------------------------------
# #93 follow-up — offsets, not slices, so window edges are not string edges
# ---------------------------------------------------------------------------


def _page_with_marker_at_tail_start() -> str:
    """A page whose tail window begins exactly with ``MARKER``."""
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    return "a" * cap + "MARKER" + "z" * (cap - 6)


def test_tail_window_does_not_create_a_fake_string_start():
    from app.services import conditional

    text = _page_with_marker_at_tail_start()

    # Slicing the window made the marker look like the start of the string, so
    # a start-anchored exclusion below suppressed every alert on the page.
    for pattern in ("^MARKER", r"\AMARKER"):
        ok, reason = conditional.should_alert(
            _monitor(alert_config={"regex_must_not_match": pattern}),
            "before",
            text,
        )
        assert (ok, reason) == (True, None), pattern


def test_lookbehind_sees_text_before_the_window():
    from app.services import conditional

    text = _page_with_marker_at_tail_start()

    # The marker is the first character of the tail window but is preceded by
    # "a" on the page; a slice dropped that character, so the lookbehind
    # failed and a must_match rule suppressed a genuine match.
    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_match": "(?<=a)MARKER"}),
        "before",
        text,
    )
    assert (ok, reason) == (True, None)


def test_head_window_does_not_make_the_page_look_finished():
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    # "CUT" ends exactly at the head window's cut, and the page continues.
    text = "a" * (cap - 3) + "CUT" + "b" * 500

    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_not_match": r"CUT$"}),
        "before",
        text,
    )
    assert (ok, reason) == (True, None)


def test_head_boundary_recheck_does_not_reach_outside_the_windows():
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    # "CUT" ends exactly on the head window's cut; "MIDDLE" sits between the
    # two windows, so neither window can see it.
    text = "a" * (cap - 3) + "CUT" + "b" * 100_000 + "MIDDLE" + "b" * 300_000
    mid = text.index("MIDDLE")
    assert cap < mid
    assert mid + len("MIDDLE") < len(text) - cap

    # The head hit at the cut is not a real match; a re-check that searched
    # forward would find "MIDDLE" out in the middle of the page and report it
    # as if a window had matched.
    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_not_match": r"CUT$|MIDDLE"}),
        "before",
        text,
    )
    assert (ok, reason) == (True, None)


def test_tail_window_still_honours_a_real_end_anchor():
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    text = "z" * (cap * 2) + " CLOSED"

    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_match": r"CLOSED$"}),
        "before",
        text,
    )
    assert (ok, reason) == (True, None)


# ---------------------------------------------------------------------------
# #88 follow-up — a bounce restarts the reaper's QUEUED clock
# ---------------------------------------------------------------------------


def test_browser_bounce_restarts_the_reaper_clock(monkeypatch):
    from app.workers import browser_checks, checks

    stale = datetime.now(UTC) - timedelta(minutes=30)
    run = SimpleNamespace(
        id=uuid4(),
        monitor_id=uuid4(),
        status=RunStatus.QUEUED.value,
        queued_at=stale,
    )
    # js_required on a readme monitor: the API rejects the combination now,
    # but a row written before that guard existed still carries it.
    monitor = SimpleNamespace(id=run.monitor_id, mode="readme", js_required=True)
    sent: list[str] = []
    bounced: list[bool] = []

    monkeypatch.setattr(
        checks,
        "run_http_check",
        SimpleNamespace(send=lambda rid: sent.append(rid)),
    )
    monkeypatch.setattr(
        browser_checks,
        "capture_run_screenshot",
        SimpleNamespace(send=lambda rid: sent.append(f"shot:{rid}")),
    )

    def _execute(run_id, fetch_fn, *, pre_run_hook=None, worker_label=""):
        bounced.append(pre_run_hook(monitor, run, SimpleNamespace(commit=lambda: None)))

    monkeypatch.setattr(browser_checks, "execute_monitored_run", _execute)

    browser_checks.run_browser_check.fn(str(run.id))

    assert bounced == [True]
    assert sent == [str(run.id)]
    # The run waited 30 minutes in the browser backlog; the HTTP worker's
    # 2-minute cutoff would read that as a stuck run unless the clock restarts.
    assert run.queued_at > stale


def test_http_bounce_restarts_the_reaper_clock(monkeypatch):
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import Monitor, MonitorRun, Workspace
    from app.services import run_reaper
    from app.workers import browser_checks, checks, run_guard

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sent: list[str] = []
    monkeypatch.setattr(
        browser_checks,
        "run_browser_check",
        SimpleNamespace(send=sent.append),
    )

    @contextmanager
    def _session():
        with factory() as db:
            yield db

    monkeypatch.setattr(run_guard, "SessionLocal", _session)

    stale = datetime.now(UTC) - timedelta(minutes=run_reaper.STUCK_QUEUED_BROWSER_MINUTES + 1)
    try:
        with factory() as db:
            ws = Workspace(name="Bounce WS", plan="free")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="JS Mon",
                url="https://example.com",
                mode="page_content",
                js_required=True,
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
                idempotency_key=f"bounce:{uuid4()}",
                scheduled_at=stale,
                queued_at=stale,
                status=RunStatus.QUEUED.value,
                attempt=1,
            )
            db.add(run)
            db.commit()
            run_id = run.id

        checks.run_http_check.fn(str(run_id))

        assert sent == [str(run_id)]
        with factory() as db:
            reaped = run_reaper.reap_stuck_runs(db)
            refreshed = db.get(MonitorRun, run_id)
            assert reaped == 0
            assert refreshed is not None
            assert refreshed.status == RunStatus.QUEUED.value
            assert refreshed.queued_at is not None
            assert refreshed.queued_at.replace(tzinfo=UTC) > stale
    finally:
        engine.dispose()


def test_unanchored_match_ending_at_head_cut_still_matches():
    """An unanchored rule ending right on the 200k cut must not be dropped."""
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    text = "a" * (cap - 8) + "in stock" + "b" * (cap + 50_000)

    for pattern in ("in stock", r"in stock.*"):
        ok, reason = conditional.should_alert(
            _monitor(alert_config={"regex_must_match": pattern}),
            "out of stock",
            text,
        )
        assert (ok, reason) == (True, None), pattern


def test_head_search_continues_after_rejected_boundary_recheck():
    """A rejected $-hit at the head cut must not skip later matches inside the head."""
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    text = "a" * (cap - 9) + "HEADREALaZ" + "b" * (2 * cap)

    ok, reason = conditional.should_alert(
        _monitor(alert_config={"regex_must_match": r"HEAD[^Z]*$|REAL"}),
        "before",
        text,
    )
    assert (ok, reason) == (True, None)


def test_head_newline_end_anchor_and_many_boundary_retries():
    from app.services import conditional

    cap = conditional._MAX_REGEX_TEXT_CHARS
    # `$` matches before a trailing `\n` at endpos - 1; full-text revalidation
    # must reject this artificial match when the page continues after `\n`.
    nl_text = "a" * (cap - 4) + "CUT\n" + "b" * (cap + 1)
    ok_nl, _ = conditional.should_alert(
        _monitor(alert_config={"regex_must_not_match": r"CUT$"}),
        "before",
        nl_text,
    )
    assert ok_nl is True

    # More than 16 rejected boundary candidates before a genuine head-only match
    # must still find the valid match inside the timeout budget.
    many_text = "a" * 20 + "MARK" + "b" * (cap - 27) + "CUT" + "z" * (cap + 1)
    ok_many, reason_many = conditional.should_alert(
        _monitor(alert_config={"regex_must_match": r"a[^z]*CUT$|MARK"}),
        "before",
        many_text,
    )
    assert (ok_many, reason_many) == (True, None)
