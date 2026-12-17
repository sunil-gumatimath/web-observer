"""AI enrichment must persist its result even when outbox rows already exist."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import app.services.ai_summary as ai_summary
import app.services.usage as usage
import app.workers.ai_enrich as ai_enrich
from app.models import ChangeEvent, Monitor, Workspace
from tests.helpers import sqlite_session_factory

CHANGE_ID = uuid.uuid4()
MONITOR_ID = uuid.uuid4()
WORKSPACE_ID = uuid.uuid4()


class _FakeSession:
    def __init__(self, change, monitor, workspace):
        self.change = change
        self.monitor = monitor
        self.workspace = workspace
        self.commit_count = 0
        self.scalar_results = [change, object()]  # ChangeEvent exists, outbox exists

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, cls, key):
        return {
            ChangeEvent: self.change,
            Monitor: self.monitor,
            Workspace: self.workspace,
        }.get(cls)

    def scalar(self, _stmt):
        return self.scalar_results.pop(0) if self.scalar_results else None

    def execute(self, _stmt):
        return SimpleNamespace(rowcount=1)

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        pass


def test_ai_enrich_commits_when_outbox_already_exists(monkeypatch):
    change = SimpleNamespace(
        id=CHANGE_ID,
        monitor_id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        is_noise=False,
        ai_summary="[Pending AI enrichment]",
        ai_enrichment_pending=True,
        diff_summary="old",
    )
    monitor = SimpleNamespace(
        id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        name="Page",
        url="https://example.com",
        mode="page_content",
        watch_note=None,
        brand=None,
        semantic_trigger=None,
        screenshots_enabled=False,
    )
    workspace = SimpleNamespace(id=WORKSPACE_ID, ai_summaries_enabled=True)
    session = _FakeSession(change, monitor, workspace)

    enrichment = SimpleNamespace(
        summary="LLM summary",
        category="content",
        title="Title",
        impact="medium",
        confidence=0.9,
        is_noise=False,
        noise_reason=None,
        tokens_used=5,
    )

    monkeypatch.setattr(ai_enrich, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        ai_enrich, "get_settings", lambda: SimpleNamespace(ai_summaries_enabled=True)
    )
    monkeypatch.setattr(ai_enrich, "workspace_llm_config", lambda w: {"model": "test"})
    monkeypatch.setattr(ai_summary, "enrich_change", lambda **kwargs: enrichment)
    monkeypatch.setattr(usage, "increment_ai_tokens", lambda *a, **k: None)
    monkeypatch.setattr(usage, "assert_can_use_ai", lambda db, ws: None)

    ai_enrich.enrich_change_event.fn(str(CHANGE_ID), "diff")

    assert change.ai_summary == "LLM summary"
    assert change.ai_enrichment_pending is False
    assert session.commit_count == 2


def test_ai_enrich_handles_renamed_monitor_and_summary_containing_ai_triage_phrase(
    monkeypatch,
):
    change = SimpleNamespace(
        id=CHANGE_ID,
        monitor_id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        is_noise=False,
        ai_summary="Old Name: likely content change. Text changed.",
        ai_enrichment_pending=True,
        diff_summary="Text changed.",
        title=None,
        impact=None,
        confidence=None,
    )
    monitor = SimpleNamespace(
        id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        name="Renamed Monitor",
        url="https://example.com",
        mode="page_content",
        watch_note="prices",
        brand=None,
        semantic_trigger=None,
        screenshots_enabled=False,
    )
    workspace = SimpleNamespace(id=WORKSPACE_ID, ai_summaries_enabled=True)
    session = _FakeSession(change, monitor, workspace)

    enrichment = SimpleNamespace(
        summary="Updated AI triage notes on the pricing page.",
        category="content",
        title="Docs update",
        impact="low",
        confidence=0.85,
        is_noise=True,
        noise_reason="Not a price change",
        tokens_used=12,
    )

    monkeypatch.setattr(ai_enrich, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        ai_enrich, "get_settings", lambda: SimpleNamespace(ai_summaries_enabled=True)
    )
    monkeypatch.setattr(ai_enrich, "workspace_llm_config", lambda w: {"model": "test"})
    monkeypatch.setattr(ai_summary, "enrich_change", lambda **kwargs: enrichment)
    monkeypatch.setattr(usage, "increment_ai_tokens", lambda *a, **k: None)
    monkeypatch.setattr(usage, "assert_can_use_ai", lambda db, ws: None)

    ai_enrich.enrich_change_event.fn(str(CHANGE_ID), "diff")

    assert change.is_noise is True
    assert str(change.ai_summary).startswith("[AI triage] Not a price change")
    assert "Updated AI triage notes on the pricing page." in str(change.ai_summary)
    assert session.commit_count == 2


def test_retry_exhaustion_queues_fallback_notification_for_committed_change(monkeypatch):
    from app.services import pipeline
    from app.workers import notifications, webhooks

    fallback_summary = "The headline changed."
    change = SimpleNamespace(
        id=CHANGE_ID,
        monitor_id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        run_id=uuid.uuid4(),
        is_noise=False,
        ai_summary="[Pending AI enrichment]",
        ai_enrichment_pending=True,
        diff_summary=fallback_summary,
        change_category="content",
        title=None,
        impact=None,
        confidence=None,
    )
    monitor = SimpleNamespace(
        id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        name="Page",
        url="https://example.com",
        mode="page_content",
        watch_note=None,
        screenshots_enabled=False,
    )
    workspace = SimpleNamespace(id=WORKSPACE_ID, ai_summaries_enabled=True)
    session = _FakeSession(change, monitor, workspace)
    session.scalar_results = [change, None]
    outbox_id = uuid.uuid4()
    webhook_id = uuid.uuid4()
    queued = {}
    events = []

    def _queue(_db, _monitor, queued_change, ctx):
        queued["change"] = queued_change
        queued["summary"] = ctx.summary
        queued["ai_summary"] = ctx.enrichment.summary
        return [outbox_id], [webhook_id]

    def _send_outbox(value):
        events.append(("outbox", value, session.commit_count))

    def _send_webhook(value):
        events.append(("webhook", value, session.commit_count))

    monkeypatch.setattr(ai_enrich, "SessionLocal", lambda: session)
    monkeypatch.setattr(pipeline, "_queue_notifications", _queue)
    monkeypatch.setattr(notifications.deliver_outbox_message, "send", _send_outbox)
    monkeypatch.setattr(webhooks.deliver_webhook_message, "send", _send_webhook)

    ai_enrich.recover_exhausted_enrichment.fn(
        {"args": [str(CHANGE_ID), "original diff"], "kwargs": {}},
        {"retries": 3},
    )

    assert queued["change"] is change
    assert queued["summary"] == fallback_summary
    assert queued["ai_summary"] == fallback_summary
    assert change.ai_summary == fallback_summary
    assert change.ai_enrichment_pending is False
    assert session.commit_count == 1
    assert events == [
        ("webhook", str(webhook_id), 1),
        ("outbox", str(outbox_id), 1),
    ]
    assert ai_enrich.enrich_change_event.options["on_retry_exhausted"] == (
        ai_enrich.recover_exhausted_enrichment.actor_name
    )


def test_retry_exhaustion_skips_noise_and_already_notified_changes(monkeypatch):
    from app.services import pipeline

    monitor = SimpleNamespace(
        id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        name="Page",
        url="https://example.com",
        mode="page_content",
    )
    workspace = SimpleNamespace(id=WORKSPACE_ID, ai_summaries_enabled=True)
    noise = SimpleNamespace(
        id=CHANGE_ID,
        monitor_id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        is_noise=True,
        ai_summary="noise",
    )
    already_notified = SimpleNamespace(
        id=uuid.uuid4(),
        monitor_id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        is_noise=False,
        ai_summary="summary",
    )
    noise_session = _FakeSession(noise, monitor, workspace)
    outbox_session = _FakeSession(already_notified, monitor, workspace)
    outbox_session.scalar_results = [already_notified, object()]
    sessions = iter([noise_session, outbox_session])
    monkeypatch.setattr(ai_enrich, "SessionLocal", lambda: next(sessions))
    queue = Mock()
    monkeypatch.setattr(pipeline, "_queue_notifications", queue)

    message = {"args": [str(CHANGE_ID)], "kwargs": {}}
    ai_enrich.recover_exhausted_enrichment.fn(message, {"retries": 3})
    ai_enrich.recover_exhausted_enrichment.fn(message, {"retries": 3})

    queue.assert_not_called()
    assert noise_session.commit_count == 0
    assert outbox_session.commit_count == 0


def test_async_pipeline_marks_pending_enrichment_for_recovery(monkeypatch):
    import app.config as app_config
    from app.services import pipeline, usage
    from app.services.ai_summary import AIEnrichment

    workspace = SimpleNamespace(id=WORKSPACE_ID, ai_summaries_enabled=True)

    class _DB:
        change = None

        def get(self, _model, _key):
            return workspace

        def add(self, row):
            self.change = row

        def flush(self):
            pass

    monkeypatch.setattr(usage, "assert_can_use_ai", lambda *_: None)
    monkeypatch.setattr(pipeline, "workspace_llm_config", lambda _workspace: {"api_key": "key"})
    monkeypatch.setattr(
        pipeline,
        "enrich_change",
        lambda **_kwargs: AIEnrichment(
            summary="Page: likely content change. Text changed.",
            category="content",
            provider="heuristic",
        ),
    )
    monkeypatch.setattr(
        app_config,
        "get_settings",
        lambda: SimpleNamespace(
            ai_async_enrichment=True,
            ai_summaries_enabled=True,
            llm_api_key="",
        ),
    )

    db = _DB()
    monitor = SimpleNamespace(
        id=MONITOR_ID,
        workspace_id=WORKSPACE_ID,
        name="Page",
        url="https://example.com",
        mode="page_content",
        watch_note=None,
        brand=None,
        semantic_trigger=None,
    )
    run = SimpleNamespace(id=uuid.uuid4(), content_hash="new-hash")
    snapshot = SimpleNamespace(id=uuid.uuid4())
    ctx = SimpleNamespace(
        summary="Text changed.",
        diff_text="diff",
        prev_snapshot_id=None,
        prev_hash=None,
        suppressed_reason=None,
    )

    pipeline._create_change_event(db, monitor, run, snapshot, ctx)

    assert db.change.ai_enrichment_pending is True


def test_stale_recovery_sweep_continues_after_one_change_fails(monkeypatch):
    from app.workers import ai_enrich

    change_ids = [uuid.uuid4(), uuid.uuid4()]
    attempts = []

    class _Result:
        def all(self):
            return change_ids

    class _Session:
        def __init__(self):
            self.commit_count = 0
            self.rollback_count = 0

        def scalars(self, _stmt):
            return _Result()

        def begin_nested(self):
            return nullcontext()

        def commit(self):
            self.commit_count += 1

        def rollback(self):
            self.rollback_count += 1

    session = _Session()

    def _recover(db, change_id, diff_text=None, *, require_pending=False):
        assert db is session
        assert require_pending is True
        attempts.append(change_id)
        if change_id == change_ids[0]:
            raise RuntimeError("transient recovery error")
        return [], []

    monkeypatch.setattr(ai_enrich, "_recover_pending_enrichment", _recover, raising=False)

    assert (
        ai_enrich.recover_stale_ai_enrichments(session, now=datetime(2026, 12, 7, 12, tzinfo=UTC))
        == 1
    )
    assert attempts == change_ids
    assert session.commit_count == 1
    assert session.rollback_count == 1


def test_dispatch_recovery_notifications_continues_on_send_failure(monkeypatch) -> None:
    from app.workers import ai_enrich, notifications, webhooks

    wh1, wh2 = uuid.uuid4(), uuid.uuid4()
    ob1, ob2 = uuid.uuid4(), uuid.uuid4()
    delivered_wh: list[str] = []
    delivered_ob: list[str] = []

    def _send_wh(wid: str) -> None:
        if wid == str(wh1):
            raise RuntimeError("broker down")
        delivered_wh.append(wid)

    def _send_ob(oid: str) -> None:
        if oid == str(ob1):
            raise RuntimeError("broker down")
        delivered_ob.append(oid)

    monkeypatch.setattr(webhooks.deliver_webhook_message, "send", _send_wh)
    monkeypatch.setattr(notifications.deliver_outbox_message, "send", _send_ob)

    ai_enrich._dispatch_recovery_notifications([ob1, ob2], [wh1, wh2])

    assert delivered_wh == [str(wh2)]
    assert delivered_ob == [str(ob2)]


def test_reap_stuck_webhook_deliveries_recovers_stranded_pending(monkeypatch) -> None:
    from datetime import timedelta

    from app.models import WebhookDelivery, WebhookEndpoint, Workspace
    from app.services import webhooks as webhook_svc
    from app.workers import webhooks as webhook_worker

    engine, factory = sqlite_session_factory()
    sent: list[str] = []
    monkeypatch.setattr(webhook_worker.deliver_webhook_message, "send", sent.append)

    old = datetime.now(UTC) - timedelta(minutes=20)
    try:
        with factory() as db:
            ws = Workspace(name="Webhook Reap WS", plan="free")
            db.add(ws)
            db.flush()
            ep = WebhookEndpoint(
                workspace_id=ws.id,
                url="https://example.com/hook",
                secret="sec",
                enabled=True,
            )
            db.add(ep)
            db.flush()
            stranded = WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "1"},
                status="pending",
                attempts=0,
                idempotency_key=f"stranded:{uuid.uuid4()}",
                created_at=old,
                updated_at=old,
            )
            retrying = WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "2"},
                status="pending",
                attempts=1,
                idempotency_key=f"retrying:{uuid.uuid4()}",
                created_at=old,
                updated_at=old,
            )
            db.add_all([stranded, retrying])
            db.commit()

            reaped = webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600)
            assert reaped == 1
            assert sent == [str(stranded.id)]
    finally:
        engine.dispose()


def test_reap_stuck_webhook_deliveries_bumps_updated_at_and_prevents_duplicate_send(
    monkeypatch,
) -> None:
    from datetime import timedelta

    from app.models import WebhookDelivery, WebhookEndpoint, Workspace
    from app.services import webhooks as webhook_svc
    from app.workers import webhooks as webhook_worker

    engine, factory = sqlite_session_factory()
    sent: list[str] = []
    posts: list[str] = []
    monkeypatch.setattr(webhook_worker.deliver_webhook_message, "send", sent.append)
    monkeypatch.setattr(
        webhook_svc,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, **kw):
            posts.append(url)
            return SimpleNamespace(status_code=200, text="ok", headers={})

    monkeypatch.setattr(webhook_svc.httpx, "Client", _FakeClient)

    old = datetime.now(UTC) - timedelta(minutes=20)
    try:
        with factory() as db:
            ws = Workspace(name="Webhook Dedup WS", plan="free")
            db.add(ws)
            db.flush()
            ep = WebhookEndpoint(
                workspace_id=ws.id,
                url="https://example.com/hook",
                secret="sec",
                enabled=True,
            )
            db.add(ep)
            db.flush()
            delivery = WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "1"},
                status="pending",
                attempts=0,
                idempotency_key=f"dedup:{uuid.uuid4()}",
                created_at=old,
                updated_at=old,
            )
            db.add(delivery)
            db.commit()

            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 1
            # A consecutive scheduler tick must not immediately re-enqueue the same row.
            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 0
            assert sent == [str(delivery.id)]

            # Even if both delayed and re-enqueued messages execute, delivery happens once.
            webhook_svc.deliver_webhook(db, delivery.id)
            webhook_svc.deliver_webhook(db, delivery.id)
            assert posts == ["https://example.com/hook"]
    finally:
        engine.dispose()


def test_reap_stuck_webhook_deliveries_only_bumps_updated_at_when_enqueue_succeeds(
    monkeypatch,
) -> None:
    from datetime import timedelta

    from app.models import WebhookDelivery, WebhookEndpoint, Workspace
    from app.services import webhooks as webhook_svc
    from app.workers import webhooks as webhook_worker

    engine, factory = sqlite_session_factory()

    should_fail = True
    sent: list[str] = []

    def _send(did: str) -> None:
        if should_fail:
            raise RuntimeError("redis temporarily unreachable")
        sent.append(did)

    monkeypatch.setattr(webhook_worker.deliver_webhook_message, "send", _send)

    old = datetime.now(UTC) - timedelta(minutes=20)
    try:
        with factory() as db:
            ws = Workspace(name="Webhook Fail Enqueue WS", plan="free")
            db.add(ws)
            db.flush()
            ep = WebhookEndpoint(
                workspace_id=ws.id,
                url="https://example.com/hook",
                secret="sec",
                enabled=True,
            )
            db.add(ep)
            db.flush()
            delivery = WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "1"},
                status="pending",
                attempts=0,
                idempotency_key=f"fail-send:{uuid.uuid4()}",
                created_at=old,
                updated_at=old,
            )
            db.add(delivery)
            db.commit()

            # Pass 1: broker fails -> updated_at must NOT be bumped, so next tick retries immediately.
            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 1
            assert sent == []

            should_fail = False
            # Pass 2: immediate retry succeeds and bumps updated_at.
            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 1
            assert sent == [str(delivery.id)]

            # Pass 3: within cooldown window, no re-enqueue.
            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 0
    finally:
        engine.dispose()


def test_reap_stuck_webhook_deliveries_rescues_stale_retries_past_backoff_window(
    monkeypatch,
) -> None:
    from datetime import timedelta

    from app.models import WebhookDelivery, WebhookEndpoint, Workspace
    from app.services import webhooks as webhook_svc
    from app.workers import webhooks as webhook_worker

    engine, factory = sqlite_session_factory()
    sent: list[str] = []
    monkeypatch.setattr(webhook_worker.deliver_webhook_message, "send", sent.append)

    active_retry_after = datetime.now(UTC) - timedelta(minutes=50)
    very_old = datetime.now(UTC) - timedelta(minutes=70)
    try:
        with factory() as db:
            ws = Workspace(name="Webhook Stale Retry WS", plan="free")
            db.add(ws)
            db.flush()
            ep = WebhookEndpoint(
                workspace_id=ws.id,
                url="https://example.com/hook",
                secret="sec",
                enabled=True,
            )
            db.add(ep)
            db.flush()
            waiting_retry_after = WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "waiting"},
                status="pending",
                attempts=1,
                idempotency_key=f"retry-after:{uuid.uuid4()}",
                created_at=active_retry_after,
                updated_at=active_retry_after,
            )
            stale_retry = WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "stale"},
                status="pending",
                attempts=2,
                idempotency_key=f"stale-retry:{uuid.uuid4()}",
                created_at=very_old,
                updated_at=very_old,
            )
            db.add_all([waiting_retry_after, stale_retry])
            db.commit()

            # 50m retry stays undisturbed (< 3900s Retry-After rescue window); 70m stale retry is rescued.
            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 1
            assert sent == [str(stale_retry.id)]
            # Cooldown updated_at was bumped even though attempts > 0, so next tick skips it.
            assert webhook_svc.reap_stuck_webhook_deliveries(db, older_than_seconds=600) == 0
    finally:
        engine.dispose()
