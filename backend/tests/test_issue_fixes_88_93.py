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


class _RetentionDB:
    """Session double: records bulk DELETEs and ORM deletes."""

    def __init__(self, *, snapshots, referenced_ids):
        self.snapshots = snapshots
        self.referenced_ids = referenced_ids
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
            return _Scalars([])
        raise AssertionError(f"unexpected statement: {text[:200]}")

    def execute(self, stmt, *_a, **_k):
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=1)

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


def test_change_events_are_purged_and_their_snapshots_freed(monkeypatch):
    from app.services import retention

    monkeypatch.setattr(retention, "get_settings", _retention_settings)
    monkeypatch.setattr(retention, "delete_object", lambda key: None)
    monkeypatch.setattr(retention, "object_exists", lambda key: False)

    snap = _snapshot(60)
    # The event that pinned this snapshot aged out earlier in the same pass,
    # so nothing references the snapshot any more.
    db = _RetentionDB(snapshots=[snap], referenced_ids=[])

    result = retention.purge_expired_snapshots(db)  # type: ignore[arg-type]

    assert result.events_deleted == 1
    assert result.snapshots_deleted == 1
    assert snap in db.deleted
    assert "change_events" in str(db.executed[0])
    assert "created_at <" in str(db.executed[0])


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
