"""Regression tests for GitHub issues #39-#47."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

# ---------------------------------------------------------------------------
# #39: per-plan seat limit enforced on invite creation and redemption
# ---------------------------------------------------------------------------


def test_assert_can_add_member_enforces_plan_seats() -> None:
    from app.services.plans import assert_can_add_member
    from app.services.usage import QuotaExceeded

    ws = SimpleNamespace(id=uuid.uuid4(), plan="free")

    class _DB:
        def __init__(self, count: int) -> None:
            self._count = count

        def scalar(self, stmt):
            return self._count

    assert_can_add_member(_DB(4), ws)
    with pytest.raises(QuotaExceeded):
        assert_can_add_member(_DB(5), ws)


def test_redeem_invite_rejects_when_workspace_at_seat_capacity() -> None:
    from app.routers.sharing import redeem_invite

    ws_id = uuid.uuid4()
    uid = uuid.uuid4()
    invite = SimpleNamespace(
        workspace_id=ws_id,
        role="member",
        expires_at=datetime.now(UTC) + timedelta(days=1),
        use_count=0,
        max_uses=10,
    )
    ws = SimpleNamespace(id=ws_id, name="Team", plan="free")

    class _DB:
        def __init__(self) -> None:
            self.rolled_back = 0

        def scalar(self, stmt):
            s = str(stmt)
            if "workspace_invites" in s:
                return invite
            if "FROM workspaces" in s:
                return ws
            if "count(" in s.lower():
                return 5
            return None

        def get(self, model, pk):
            return ws

        def execute(self, stmt):
            return SimpleNamespace(rowcount=1)

        def rollback(self):
            self.rolled_back += 1

    from starlette.requests import Request

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    db = _DB()
    principal = SimpleNamespace(user=SimpleNamespace(id=uid))
    with pytest.raises(HTTPException) as exc:
        redeem_invite(req, "tok", db, principal)
    assert exc.value.status_code == 409
    assert db.rolled_back == 1


# ---------------------------------------------------------------------------
# #40: change_activity groups in SQL with no 20k row cap
# ---------------------------------------------------------------------------


def test_change_activity_uses_sql_group_by_without_20k_limit() -> None:
    from app.routers.monitors_history import change_activity

    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    today_str = now.date().isoformat()
    ws_id = uuid.uuid4()

    class _DB:
        def __init__(self) -> None:
            self.seen_query = ""

        def execute(self, q):
            self.seen_query = str(q)
            return self

        def all(self):
            # Simulates grouped SQL rows exceeding 20,000 events
            return [(today_str, "pricing", 25_000), (today_str, None, 5_000)]

    db = _DB()
    out = change_activity(ws_id, db, SimpleNamespace(id=ws_id), days=14)
    assert "GROUP BY" in db.seen_query.upper()
    assert "LIMIT" not in db.seen_query.upper()
    assert out.total == 30_000
    assert out.counts[-1] == 30_000


# ---------------------------------------------------------------------------
# #45: notification-channel test endpoint enforces daily notification quota
# ---------------------------------------------------------------------------


def test_notification_channel_test_checks_and_increments_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import Request

    from app.routers import notifications
    from app.services import usage

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free")
    channel = SimpleNamespace(
        id=ch_id, workspace_id=ws_id, type="slack", address="https://hooks.slack.com/x"
    )

    class _DB:
        def __init__(self) -> None:
            self.committed = 0
            self.added = []

        def scalar(self, stmt):
            return channel

        def add(self, obj):
            self.added.append(obj)

        def flush(self):
            return None

        def rollback(self):
            return None

        def commit(self):
            self.committed += 1

    called = {"inc": 0}
    monkeypatch.setattr(usage, "assert_can_use_notifications", lambda db, w: None)
    monkeypatch.setattr(
        usage,
        "increment_notifications",
        lambda db, wid, n=1: called.__setitem__("inc", called["inc"] + 1),
    )
    import app.workers.notifications as notif_worker

    monkeypatch.setattr(notif_worker, "_send_slack", lambda *a, **k: None)

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    db = _DB()
    res = notifications.test_notification_channel(req, ws_id, ch_id, db, ws)
    assert res["ok"] is True
    assert called["inc"] == 1
    assert db.committed == 1

    def _raise_quota(db, w):
        raise usage.QuotaExceeded("Daily notification quota exceeded (200/day)")

    monkeypatch.setattr(usage, "assert_can_use_notifications", _raise_quota)
    with pytest.raises(HTTPException) as exc:
        notifications.test_notification_channel(req, ws_id, ch_id, db, ws)
    assert exc.value.status_code == 429


# ---------------------------------------------------------------------------
# #46: webhook delivery retry rejects in-flight deliveries and keeps attempts
# ---------------------------------------------------------------------------


def test_webhook_retry_rejects_processing_and_preserves_attempts() -> None:
    from starlette.requests import Request

    from app.routers.enterprise import retry_webhook_delivery

    ws_id = uuid.uuid4()
    del_id = uuid.uuid4()
    processing = SimpleNamespace(id=del_id, workspace_id=ws_id, status="processing", attempts=2)

    class _DB:
        def scalar(self, stmt):
            return processing

        def execute(self, stmt):
            raise AssertionError("Should not update non-failed delivery")

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    res = retry_webhook_delivery(
        req,
        ws_id,
        del_id,
        _DB(),
        SimpleNamespace(user_id=uuid.uuid4()),
        SimpleNamespace(id=ws_id),
    )
    assert res["retried"] is False
    assert res["status"] == "processing"


def test_webhook_retry_failed_compiles_and_preserves_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import create_engine, select
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session
    from starlette.requests import Request

    from app.models.entities import WebhookDelivery, WebhookEndpoint
    from app.routers import enterprise
    from app.workers import webhooks as webhook_workers

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    ws_id = uuid.uuid4()
    ep_id = uuid.uuid4()
    del_id = uuid.uuid4()
    endpoint = SimpleNamespace(id=ep_id, workspace_id=ws_id, enabled=True)
    exhausted = SimpleNamespace(
        id=del_id, workspace_id=ws_id, endpoint_id=ep_id, status="failed", attempts=5
    )

    class _ExhaustedDB:
        def scalar(self, stmt):
            return exhausted

        def execute(self, stmt):
            raise AssertionError("Should not re-enqueue delivery at attempt cap")

    exhausted_res = enterprise.retry_webhook_delivery(
        req,
        ws_id,
        del_id,
        _ExhaustedDB(),
        SimpleNamespace(user_id=uuid.uuid4(), email="admin@example.com"),
        SimpleNamespace(id=ws_id),
    )
    assert exhausted_res["retried"] is False
    assert exhausted_res["status"] == "failed"

    failed = SimpleNamespace(
        id=del_id, workspace_id=ws_id, endpoint_id=ep_id, status="failed", attempts=4
    )
    executed_stmts = []
    sent_ids: list[str] = []

    class _DB:
        def scalar(self, stmt):
            return endpoint if "webhook_endpoints" in str(stmt) else failed

        def execute(self, stmt):
            # Compile against Postgres dialect to catch nonexistent columns (e.g. next_attempt_at).
            compiled = stmt.compile(dialect=postgresql.dialect())
            executed_stmts.append((stmt, str(compiled), compiled.params))
            return SimpleNamespace(rowcount=1)

        def commit(self):
            return None

    monkeypatch.setattr(enterprise, "write_audit", lambda *a, **k: None)
    monkeypatch.setattr(webhook_workers.deliver_webhook_message, "send", sent_ids.append)

    res = enterprise.retry_webhook_delivery(
        req,
        ws_id,
        del_id,
        _DB(),
        SimpleNamespace(user_id=uuid.uuid4(), email="admin@example.com"),
        SimpleNamespace(id=ws_id),
    )
    assert res["retried"] is True
    assert res["status"] == "pending"
    assert sent_ids == [str(del_id)]
    assert len(executed_stmts) == 1
    _stmt, sql_text, _params = executed_stmts[0]
    assert "attempts" not in sql_text.split("SET")[1].split("WHERE")[0]

    # Also verify end-to-end against an in-memory SQLite table for WebhookDelivery
    eng = create_engine("sqlite:///:memory:")
    WebhookEndpoint.__table__.create(bind=eng)
    WebhookDelivery.__table__.create(bind=eng)
    with Session(eng) as s:
        s.add(
            WebhookEndpoint(
                id=ep_id,
                workspace_id=ws_id,
                url="https://example.com/hook",
                secret="secret-value",
                enabled=True,
            )
        )
        row = WebhookDelivery(
            id=del_id,
            endpoint_id=ep_id,
            workspace_id=ws_id,
            event_type="change.detected",
            payload={"a": 1},
            status="failed",
            attempts=4,
            last_error="HTTP 500",
            idempotency_key=f"idem-{del_id}",
        )
        s.add(row)
        s.commit()

        res2 = enterprise.retry_webhook_delivery(
            req,
            ws_id,
            del_id,
            s,
            SimpleNamespace(user_id=uuid.uuid4(), email="admin@example.com"),
            SimpleNamespace(id=ws_id),
        )
        assert res2["retried"] is True
        refreshed = s.scalar(select(WebhookDelivery).where(WebhookDelivery.id == del_id))
        assert refreshed is not None
        assert refreshed.status == "pending"
        assert refreshed.attempts == 4
        assert refreshed.last_error is None
    eng.dispose()


# ---------------------------------------------------------------------------
# #47: CSV cells neutralize spreadsheet formula injection
# ---------------------------------------------------------------------------


def test_csv_cell_neutralizes_formula_prefixes() -> None:
    from app.routers.enterprise import _csv_cell

    for dangerous in (
        '=HYPERLINK("http://evil","x")',
        "+cmd",
        "-1+1",
        "@SUM(1,2)",
        "\t=1",
        "\r=1",
        "\n=1",
    ):
        escaped = _csv_cell(dangerous)
        assert isinstance(escaped, str)
        assert escaped.startswith("'")
        assert escaped[1:] == dangerous

    assert _csv_cell("normal name") == "normal name"
    assert _csv_cell(None) == ""
    assert _csv_cell(42) == 42


def test_bulk_import_accepts_blank_alert_config_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import bulk_import

    monkeypatch.setattr(
        bulk_import, "get_plan", lambda ws: SimpleNamespace(name="free", min_interval_minutes=5)
    )
    monkeypatch.setattr(bulk_import, "validate_url_for_fetch", lambda *a, **k: None)
    monkeypatch.setattr(bulk_import, "assert_can_create_monitor", lambda *a, **k: None)

    class _Scalars:
        def all(self):
            return []

    class _DB:
        def scalars(self, stmt):
            return _Scalars()

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

        def flush(self):
            return None

    rows = [{"name": "ok", "url": "https://example.com", "alert_config": "   "}]
    res = bulk_import.import_monitors(_DB(), SimpleNamespace(id=uuid.uuid4(), plan="free"), rows)
    assert len(res.created) == 1
    assert res.errors == []


def test_provider_fallback_enforces_max_response_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import context_dev
    from app.services.fetcher import FetchError, FetchResult
    from app.workers.checks import fetch_page_with_provider_fallback

    monkeypatch.setattr(context_dev, "is_configured", lambda: True)
    monkeypatch.setattr(context_dev, "scrape_markdown", lambda url, timeout_seconds=30: "x" * 1024)

    def fake_primary(url, **kwargs):
        return FetchResult(
            final_url=url,
            status_code=429,
            content=b"rate limited",
            text="rate limited",
            content_type="text/html",
            latency_ms=10,
        )

    with pytest.raises(FetchError) as exc:
        fetch_page_with_provider_fallback(
            "https://example.com",
            monitor_mode="page_content",
            timeout_seconds=30,
            max_response_bytes=100,
            primary=fake_primary,
        )
    assert exc.value.code == "response_too_large"
