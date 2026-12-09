"""Invariant verification and regression tests for counterexamples found in audit."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.models.entities import OutboxStatus
from app.routers.sharing import _is_expired
from app.scheduler import _claim_slot
from app.services.adaptive import note_check_outcome
from app.services.digest import due_digest_workspaces
from app.workers.notifications import reap_stuck_outbox_messages


def test_invariant_reap_stuck_processing_outbox_resets_to_pending(monkeypatch) -> None:
    """Counterexample 3.2a: stuck PROCESSING outbox rows must reset to PENDING via fenced UPDATE."""
    stuck = SimpleNamespace(
        id=uuid.uuid4(),
        status=OutboxStatus.PROCESSING.value,
        attempts=1,
        last_error=None,
        updated_at=datetime.now(UTC) - timedelta(seconds=1200),
    )

    fake_db = MagicMock()
    fake_db.scalars.return_value.all.return_value = [stuck]
    fake_db.execute.return_value = SimpleNamespace(rowcount=1)

    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.notifications.deliver_outbox_message",
        SimpleNamespace(send=lambda oid: enqueued.append(oid)),
    )

    reaped = reap_stuck_outbox_messages(fake_db, older_than_seconds=600)
    assert reaped == 1
    assert fake_db.execute.called
    assert enqueued == [str(stuck.id)]


def test_invariant_sharing_naive_expires_at_does_not_crash() -> None:
    """Counterexample 2.1a: naive expires_at from SQLite/legacy rows must compare safely to UTC."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert _is_expired(datetime(2026, 6, 1, 11, 0), now) is True
    assert _is_expired(datetime(2026, 6, 1, 13, 0), now) is False
    assert _is_expired(None, now) is False


def test_invariant_digest_invalid_hour_does_not_crash_batch() -> None:
    """Counterexample 4.3a: an out-of-range digest_hour_utc must be skipped, not crash batch."""
    now = datetime(2026, 6, 1, 14, 10, tzinfo=UTC)
    bad_ws = SimpleNamespace(id=uuid.uuid4(), digest_cadence="daily", digest_hour_utc=99)
    good_ws = SimpleNamespace(id=uuid.uuid4(), digest_cadence="daily", digest_hour_utc=14)

    fake_db = MagicMock()
    fake_db.scalars.return_value.all.return_value = [bad_ws, good_ws]

    due = due_digest_workspaces(fake_db, now=now)
    assert len(due) == 1
    assert due[0][0] is good_ws


def test_invariant_adaptive_zero_base_interval_never_resets_to_zero() -> None:
    """Counterexample 4.4a: base_interval_minutes=0 must not reset schedule_interval_minutes=0."""
    mon = SimpleNamespace(
        base_interval_minutes=0,
        schedule_interval_minutes=15,
        consecutive_unchanged=3,
    )
    note_check_outcome(mon, changed=True, succeeded=True)
    assert mon.base_interval_minutes >= 1
    assert mon.schedule_interval_minutes >= 1


def test_invariant_multiday_claim_slot_never_exceeds_now_on_dst_spring_forward() -> None:
    """Counterexample 4.5a: multi-day _claim_slot must satisfy slot <= now even on DST gap."""
    # Test every 15 minutes across the US spring-forward day (2026-03-08) for 2-day and 7-day intervals
    start = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    for minutes in (2880, 10080):
        for step in range(96):
            now = start + timedelta(minutes=15 * step)
            slot = _claim_slot(now, minutes, timezone="America/New_York")
            assert slot <= now, f"slot {slot} > now {now} for interval={minutes}"


def test_invariant_extract_preserves_main_inside_cookie_wrapper_and_nested_boilerplate() -> None:
    """Cookie/boilerplate stripping must never delete <main> ancestors or crash on nested nodes."""
    from app.services.extract import extract_markdown

    html = (
        "<html><body>"
        "<nav><button>Menu</button></nav>"
        '<div id="cookie-banner"><main><p>We use cookies to keep real article content.</p></main></div>'
        "</body></html>"
    )
    out = extract_markdown(html)
    assert "real article content" in out
    assert "Menu" not in out
