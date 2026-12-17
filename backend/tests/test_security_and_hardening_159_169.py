"""Regression tests for security, concurrency, and hardening issues #159-#169."""

from __future__ import annotations

import sys
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app import rate_limit, scheduler
from app.auth import AuthPrincipal, get_current_principal, verify_clerk_token
from app.config import Settings, get_settings
from app.db import get_db
from app.models import (
    ApiKey,
    ChangeEvent,
    Monitor,
    MonitorRun,
    NotificationChannel,
    NotificationDelivery,
    NotificationOutbox,
    ShareLink,
    Snapshot,
    UsageCounter,
    User,
    Workspace,
    WorkspaceInvite,
    WorkspaceMember,
)
from app.models.entities import OutboxStatus, RunStatus
from app.routers import enterprise, monitors, notifications, sharing
from app.schemas import MonitorCreate, MonitorUpdate
from app.security.ssrf import (
    MAX_PINNED_CONNECT_IPS,
    SSRFError,
    is_same_browser_origin,
    pinned_post,
    validate_url_for_fetch,
)
from app.services import browser_fetch as bf
from app.services import fetcher as fetcher_svc
from app.services import pipeline, usage
from app.services import webhooks as webhook_svc
from app.services.ai_summary import AIEnrichment
from app.services.api_keys import create_api_key
from app.services.tokens import hash_token
from app.workers import ai_enrich, run_guard
from app.workers import notifications as notif_worker
from tests.helpers import make_request, sqlite_session_factory


@pytest.fixture(autouse=True)
def _isolate_app_lifespan_engine(monkeypatch) -> Iterator[None]:
    """Keep TestClient(main_module.app) lifespan independent of external Postgres."""
    lifespan_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr(main_module, "engine", lifespan_engine)
    try:
        yield
    finally:
        lifespan_engine.dispose()


# ---------------------------------------------------------------------------
# #159: Browser fetch SSRF isolation (context.route, WebSocket, popup, SW, origin)
# ---------------------------------------------------------------------------


def test_is_same_browser_origin_checks_scheme_host_and_port() -> None:
    assert is_same_browser_origin("https://example.com/a", "https://example.com/b") is True
    assert is_same_browser_origin("https://EXAMPLE.com.:443/a", "https://example.com/b") is True
    assert is_same_browser_origin("http://example.com/a", "https://example.com/b") is False
    assert is_same_browser_origin("https://example.com:8443/a", "https://example.com/b") is False
    assert is_same_browser_origin("https://user@example.com/a", "https://example.com/b") is False
    assert is_same_browser_origin("https://sub.example.com/a", "https://example.com/b") is False

    assert (
        is_same_browser_origin(
            "wss://example.com/ws",
            "https://example.com/app",
            allow_websocket_schemes=True,
        )
        is True
    )
    assert (
        is_same_browser_origin(
            "ws://example.com/ws",
            "https://example.com/app",
            allow_websocket_schemes=True,
        )
        is False
    )
    assert (
        is_same_browser_origin(
            "ws://127.0.0.1:6379/",
            "https://example.com/app",
            allow_websocket_schemes=True,
        )
        is False
    )


def test_browser_fetch_installs_context_route_ws_popup_and_sw_block(monkeypatch) -> None:
    recorded: dict[str, object] = {
        "context_kwargs": None,
        "context_routes": [],
        "ws_events": [],
        "closed_popups": [],
        "page_routes": [],
    }

    class _FakeWebSocketRoute:
        def __init__(self, url: str) -> None:
            self.url = url

        def close(self, *, code: int | None = None, reason: str | None = None) -> None:
            recorded["ws_events"].append(("close", self.url, code, reason))  # type: ignore[attr-defined]

        def connect_to_server(self) -> None:
            recorded["ws_events"].append(("connect", self.url))  # type: ignore[attr-defined]

    class _FakePage:
        def __init__(self, name: str = "primary") -> None:
            self.name = name
            self.url = "https://example.com/"
            self._events: dict[str, list] = {}

        def add_init_script(self, script: str) -> None:
            pass

        def route(self, pattern: str, handler) -> None:
            recorded["page_routes"].append((self.name, pattern))  # type: ignore[attr-defined]

        def on(self, event: str, handler) -> None:
            self._events.setdefault(event, []).append(handler)

        def close(self) -> None:
            recorded["closed_popups"].append(self.name)  # type: ignore[attr-defined]

        def goto(self, url: str, wait_until=None, timeout=None):
            return SimpleNamespace(status=200, headers={})

        def wait_for_load_state(self, state: str, timeout=None) -> None:
            pass

        def content(self) -> str:
            return "<html><body>Hello</body></html>"

    primary_page = _FakePage("primary")

    class _FakeContext:
        def __init__(self) -> None:
            self._events: dict[str, list] = {}
            self._http_handler = None
            self._ws_handler = None

        def new_page(self):
            return primary_page

        def route(self, pattern: str, handler) -> None:
            self._http_handler = handler
            recorded["context_routes"].append(pattern)  # type: ignore[attr-defined]

        def route_web_socket(self, pattern: str, handler) -> None:
            self._ws_handler = handler

        def on(self, event: str, handler) -> None:
            self._events.setdefault(event, []).append(handler)

        def close(self) -> None:
            # Exercise registered context guards before closing.
            assert self._http_handler is not None
            for req_url, expected in [
                ("https://example.com/app.js", "continue"),
                ("https://example.com:8443/secret", "abort"),
                ("http://example.com/downgrade", "abort"),
                ("http://169.254.169.254/latest", "abort"),
            ]:
                outcomes: list[str] = []
                route_obj = SimpleNamespace(
                    continue_=lambda o=outcomes: o.append("continue"),
                    abort=lambda o=outcomes: o.append("abort"),
                )
                self._http_handler(route_obj, SimpleNamespace(url=req_url, resource_type="script"))
                assert outcomes == [expected], f"{req_url} -> {outcomes}"

            assert self._ws_handler is not None
            self._ws_handler(_FakeWebSocketRoute("ws://127.0.0.1:6379/"))
            self._ws_handler(_FakeWebSocketRoute("wss://example.com:8443/ws"))
            self._ws_handler(_FakeWebSocketRoute("wss://example.com/ws"))

            popup = _FakePage("popup")
            for h in self._events.get("page", []):
                h(primary_page)
                h(popup)

    class _FakeBrowser:
        def new_context(self, **kw):
            recorded["context_kwargs"] = kw
            return _FakeContext()

        def close(self) -> None:
            pass

    class _FakePW:
        chromium = SimpleNamespace(launch=lambda **kw: _FakeBrowser())

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    fake_sync = SimpleNamespace(TimeoutError=TimeoutError, sync_playwright=lambda: _FakePW())
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync)
    monkeypatch.setattr(
        bf,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )

    res = bf._fetch_url_browser_inline(
        "https://example.com/", timeout_seconds=10, max_response_bytes=1024 * 1024
    )
    assert res.status_code == 200
    assert recorded["context_kwargs"]["service_workers"] == "block"  # type: ignore[index]
    assert recorded["context_routes"] == ["**/*"]
    assert recorded["page_routes"] == []
    assert ("close", "ws://127.0.0.1:6379/", 1008, "Blocked") in recorded["ws_events"]  # type: ignore[operator]
    assert ("close", "wss://example.com:8443/ws", 1008, "Blocked") in recorded["ws_events"]  # type: ignore[operator]
    assert ("connect", "wss://example.com/ws") in recorded["ws_events"]  # type: ignore[operator]
    assert recorded["closed_popups"] == ["popup"]


# ---------------------------------------------------------------------------
# #160: API keys cannot escape workspace scope or survive creator removal/demotion
# ---------------------------------------------------------------------------


def test_api_key_rejected_on_workspace_create_and_invite_redeem(monkeypatch) -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            owner = User(clerk_user_id="u_owner", email="owner@example.com")
            ws = Workspace(name="WS A")
            db.add_all([owner, ws])
            db.flush()
            db.add(WorkspaceMember(workspace_id=ws.id, user_id=owner.id, role="owner"))
            _key_row, raw_key = create_api_key(
                db, workspace_id=ws.id, name="viewer-key", created_by=owner.id, role="viewer"
            )
            inv = WorkspaceInvite(
                workspace_id=ws.id,
                token_hash=hash_token("inv_tok_123"),
                token_prefix="inv_tok_",
                created_by_user_id=owner.id,
                role="admin",
                max_uses=5,
            )
            db.add(inv)
            db.commit()

        def _override_db():
            with factory() as session:
                yield session

        monkeypatch.setattr("app.db.SessionLocal", factory)
        main_module.app.dependency_overrides[get_db] = _override_db
        try:
            with TestClient(main_module.app) as client:
                r_ws = client.post(
                    "/api/v1/workspaces",
                    json={"name": "Escaped WS"},
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_ws.status_code == 403

                r_inv = client.post(
                    "/api/v1/invites/inv_tok_123/redeem",
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_inv.status_code == 403
        finally:
            main_module.app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()


def test_api_key_respects_creator_demotion_and_is_revoked_on_member_removal(
    monkeypatch,
) -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            owner = User(clerk_user_id="u_own", email="own@example.com")
            admin_user = User(clerk_user_id="u_adm", email="adm@example.com")
            ws = Workspace(name="Team WS")
            db.add_all([owner, admin_user, ws])
            db.flush()
            db.add_all(
                [
                    WorkspaceMember(workspace_id=ws.id, user_id=owner.id, role="owner"),
                    WorkspaceMember(workspace_id=ws.id, user_id=admin_user.id, role="admin"),
                ]
            )
            key_row, raw_key = create_api_key(
                db,
                workspace_id=ws.id,
                name="admin-key",
                created_by=admin_user.id,
                role="admin",
            )
            db.commit()
            ws_id, owner_id, admin_id, key_id = ws.id, owner.id, admin_user.id, key_row.id

        def _override_db():
            with factory() as session:
                yield session

        monkeypatch.setattr("app.db.SessionLocal", factory)
        main_module.app.dependency_overrides[get_db] = _override_db
        try:
            with TestClient(main_module.app) as client:
                # While creator is admin, key can list/create invites (admin route).
                r_ok = client.get(
                    f"/api/v1/workspaces/{ws_id}/invites",
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_ok.status_code == 200

                # Demote creator to viewer -> admin key is clamped to viewer -> 403.
                with factory() as db:
                    owner_principal = AuthPrincipal(
                        user=db.get(User, owner_id), is_internal=False, email="own@example.com"
                    )
                    enterprise.update_member_role(
                        ws_id,
                        admin_id,
                        enterprise.MemberRoleUpdate(role="viewer"),
                        db,
                        owner_principal,
                        db.get(Workspace, ws_id),  # type: ignore[arg-type]
                    )

                r_demoted = client.get(
                    f"/api/v1/workspaces/{ws_id}/invites",
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_demoted.status_code == 403

                # Remove creator -> key is revoked in DB and returns 401.
                with factory() as db:
                    owner_principal = AuthPrincipal(
                        user=db.get(User, owner_id), is_internal=False, email="own@example.com"
                    )
                    enterprise.remove_member(
                        ws_id,
                        admin_id,
                        db,
                        owner_principal,
                        db.get(Workspace, ws_id),  # type: ignore[arg-type]
                    )
                    revoked = db.get(ApiKey, key_id)
                    assert revoked is not None
                    assert revoked.revoked_at is not None

                r_removed = client.get(
                    f"/api/v1/workspaces/{ws_id}/monitors",
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_removed.status_code == 401
        finally:
            main_module.app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #161: Misrouted-run requeue fences against terminal runs
# ---------------------------------------------------------------------------


def test_requeue_misrouted_run_does_not_resurrect_succeeded_run() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Fence WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                workspace_id=ws.id,
                name="M",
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
            run = MonitorRun(
                monitor_id=mon.id,
                workspace_id=ws.id,
                config_version=1,
                idempotency_key=f"fence:{uuid.uuid4()}",
                scheduled_at=datetime.now(UTC),
                queued_at=datetime.now(UTC),
                status=RunStatus.QUEUED.value,
                attempt=1,
            )
            db.add(run)
            db.commit()
            run_id = run.id

        sent: list[str] = []
        target = SimpleNamespace(send=lambda rid: sent.append(rid))

        # Worker A holds stale QUEUED object; Worker B completes the run in DB.
        with factory() as db_a, factory() as db_b:
            stale_run = db_a.get(MonitorRun, run_id)
            assert stale_run is not None
            live_run = db_b.get(MonitorRun, run_id)
            assert live_run is not None
            live_run.status = RunStatus.SUCCEEDED.value
            live_run.finished_at = datetime.now(UTC)
            db_b.commit()

            run_guard.requeue_misrouted_run(db_a, stale_run, target, str(run_id))

        with factory() as db:
            final_run = db.get(MonitorRun, run_id)
            assert final_run is not None
            assert final_run.status == RunStatus.SUCCEEDED.value
        assert sent == []
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #162: Daily check quota atomically reserved per run (no batch overshoot)
# ---------------------------------------------------------------------------


def test_scheduler_reserves_check_quota_atomically_without_overshoot(monkeypatch) -> None:
    engine, factory = sqlite_session_factory()
    try:
        now = datetime.now(UTC)
        with factory() as db:
            ws = Workspace(name="Check Quota WS", plan="free")
            db.add(ws)
            db.flush()
            # Free plan allows 5000/day; leave exactly 1 slot remaining.
            db.add(
                UsageCounter(
                    workspace_id=ws.id,
                    period_start=usage.period_start_utc(now),
                    checks_count=4999,
                )
            )
            for idx in range(5):
                db.add(
                    Monitor(
                        workspace_id=ws.id,
                        name=f"M{idx}",
                        url=f"https://example.com/{idx}",
                        mode="page_content",
                        schedule_interval_minutes=60,
                        timezone="UTC",
                        next_run_at=now - timedelta(minutes=1),
                        enabled=True,
                        config_version=1,
                    )
                )
            db.commit()
            ws_id = ws.id

        monkeypatch.setattr(scheduler, "SessionLocal", factory)
        claimed = scheduler.claim_due_monitors(50)
        assert len(claimed) == 1
        reserved_run_id = claimed[0][0]

        with factory() as db:
            runs = db.scalars(select(MonitorRun).where(MonitorRun.workspace_id == ws_id)).all()
            assert len(runs) == 1
            assert runs[0].quota_reserved is True
            counter = db.scalar(select(UsageCounter).where(UsageCounter.workspace_id == ws_id))
            assert counter is not None
            assert counter.checks_count == 5000

        # Executing the reserved run must NOT double-charge checks_count.
        monkeypatch.setattr(run_guard, "SessionLocal", factory)
        monkeypatch.setattr(run_guard, "assert_domain_allowed", lambda u: "example.com")
        monkeypatch.setattr(run_guard, "acquire_domain_slot", lambda d: None)
        monkeypatch.setattr(run_guard, "release_domain_slot", lambda d: None)
        monkeypatch.setattr(run_guard, "record_domain_success", lambda d: None)
        monkeypatch.setattr(run_guard, "enqueue_outbox", lambda ids: None)
        monkeypatch.setattr(pipeline, "put_bytes", lambda **kw: kw["key"])

        html = b"<html><body><p>reserved check</p></body></html>"
        run_guard.execute_monitored_run(
            str(reserved_run_id),
            lambda m, d: fetcher_svc.FetchResult(
                final_url=m.url,
                status_code=200,
                content=html,
                text=html.decode(),
                content_type="text/html",
                latency_ms=5,
            ),
        )
        with factory() as db:
            counter = db.scalar(select(UsageCounter).where(UsageCounter.workspace_id == ws_id))
            assert counter is not None
            assert counter.checks_count == 5000
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #163: Notification channel RBAC, Slack/Discord URL masking, and PATCH dedupe
# ---------------------------------------------------------------------------


def test_notification_channels_mask_webhooks_for_non_admins_and_require_admin_to_mutate() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            admin = User(clerk_user_id="nc_adm", email="adm@example.com")
            member = User(clerk_user_id="nc_mem", email="mem@example.com")
            viewer = User(clerk_user_id="nc_view", email="view@example.com")
            ws = Workspace(name="Channel WS")
            db.add_all([admin, member, viewer, ws])
            db.flush()
            db.add_all(
                [
                    WorkspaceMember(workspace_id=ws.id, user_id=admin.id, role="admin"),
                    WorkspaceMember(workspace_id=ws.id, user_id=member.id, role="member"),
                    WorkspaceMember(workspace_id=ws.id, user_id=viewer.id, role="viewer"),
                ]
            )
            ch1 = NotificationChannel(
                workspace_id=ws.id,
                type="slack",
                address="https://hooks.slack.com/services/T00/B00/SECRET_TOKEN_1",
                enabled=True,
            )
            ch2 = NotificationChannel(
                workspace_id=ws.id,
                type="slack",
                address="https://hooks.slack.com/services/T00/B00/SECRET_TOKEN_2",
                enabled=True,
            )
            db.add_all([ch1, ch2])
            db.commit()
            ws_id, admin_id, member_id, viewer_id = ws.id, admin.id, member.id, viewer.id
            ch2_id = ch2.id

        active_user_id = viewer_id

        def _override_db():
            with factory() as session:
                yield session

        def _override_principal(db=Depends(get_db)):
            u = db.get(User, active_user_id)
            return AuthPrincipal(user=u, is_internal=False, email=u.email)

        main_module.app.dependency_overrides[get_db] = _override_db
        main_module.app.dependency_overrides[get_current_principal] = _override_principal
        try:
            with TestClient(main_module.app) as client:
                # Viewer sees masked webhook URLs, no secret token.
                r_view = client.get(f"/api/v1/workspaces/{ws_id}/notification-channels")
                assert r_view.status_code == 200
                addrs = [item["address"] for item in r_view.json()]
                assert all("SECRET_TOKEN" not in a for a in addrs)

                # Member cannot create, patch, delete, or test channels.
                active_user_id = member_id
                assert (
                    client.post(
                        f"/api/v1/workspaces/{ws_id}/notification-channels",
                        json={"type": "email", "address": "a@example.com"},
                    ).status_code
                    == 403
                )
                assert (
                    client.patch(
                        f"/api/v1/workspaces/{ws_id}/notification-channels/{ch2_id}",
                        json={"enabled": False},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        f"/api/v1/workspaces/{ws_id}/notification-channels/{ch2_id}",
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/workspaces/{ws_id}/notification-channels/{ch2_id}/test",
                    ).status_code
                    == 403
                )

                # Admin sees full address and PATCH blocks cloning onto an existing address.
                active_user_id = admin_id
                r_admin = client.get(f"/api/v1/workspaces/{ws_id}/notification-channels")
                assert r_admin.status_code == 200
                assert any("SECRET_TOKEN_1" in item["address"] for item in r_admin.json())

                with pytest.MonkeyPatch.context() as mp:
                    mp.setattr(
                        notifications,
                        "validate_url_for_fetch",
                        lambda url, resolve_dns=True: SimpleNamespace(url=url),
                    )
                    r_dup = client.patch(
                        f"/api/v1/workspaces/{ws_id}/notification-channels/{ch2_id}",
                        json={"address": "https://hooks.slack.com/services/T00/B00/SECRET_TOKEN_1"},
                    )
                assert r_dup.status_code == 409
        finally:
            main_module.app.dependency_overrides.pop(get_db, None)
            main_module.app.dependency_overrides.pop(get_current_principal, None)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #164: AI enrichment atomic claim prevents concurrent double-billing
# ---------------------------------------------------------------------------


def test_ai_enrich_atomic_claim_blocks_concurrent_duplicate_and_allows_expired_claim(
    monkeypatch,
) -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="AI Claim WS", ai_summaries_enabled=True)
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
                content_hash="h2",
                normalized_text="new",
            )
            db.add(snap)
            db.flush()
            change = ChangeEvent(
                workspace_id=ws.id,
                monitor_id=mon.id,
                new_snapshot_id=snap.id,
                new_hash="h2",
                diff_summary="Changed",
                ai_summary="Site: likely content change. Changed",
                ai_enrichment_pending=True,
            )
            db.add(change)
            db.commit()
            ws_id, change_id = ws.id, change.id

        llm_calls = 0

        def _enrich(**_kw):
            nonlocal llm_calls
            llm_calls += 1
            if llm_calls == 1:
                # While worker 1 is mid-LLM call, a concurrent duplicate arrives.
                ai_enrich.enrich_change_event.fn(str(change_id), "diff")
            return AIEnrichment(
                summary="Real AI summary",
                category="content",
                provider="test",
                tokens_used=42,
                title="Updated",
                impact="medium",
                confidence=0.9,
            )

        monkeypatch.setattr(ai_enrich, "SessionLocal", factory)
        monkeypatch.setattr(
            ai_enrich, "get_settings", lambda: SimpleNamespace(ai_summaries_enabled=True)
        )
        monkeypatch.setattr(ai_enrich, "workspace_llm_config", lambda w: {"api_key": "k"})
        monkeypatch.setattr("app.services.ai_summary.enrich_change", _enrich)
        monkeypatch.setattr("app.services.usage.assert_can_use_ai", lambda db, w: None)
        monkeypatch.setattr("app.services.pipeline._queue_notifications", lambda *a, **k: ([], []))

        ai_enrich.enrich_change_event.fn(str(change_id), "diff")
        assert llm_calls == 1
        with factory() as db:
            counter = db.scalar(select(UsageCounter).where(UsageCounter.workspace_id == ws_id))
            assert counter is not None
            assert counter.ai_tokens == 42
            ev = db.get(ChangeEvent, change_id)
            assert ev is not None
            assert ev.ai_enrichment_pending is False
            assert ev.ai_enrichment_claimed_at is None

        # Simulate a crashed worker whose claim TTL has expired -> recovery/retry can reclaim.
        with factory() as db:
            ev = db.get(ChangeEvent, change_id)
            assert ev is not None
            ev.ai_summary = "Site: likely content change. Changed"
            ev.ai_enrichment_pending = True
            ev.ai_enrichment_claimed_at = datetime.now(UTC) - timedelta(minutes=10)
            ev.title = None
            ev.impact = None
            ev.confidence = None
            db.commit()

        ai_enrich.enrich_change_event.fn(str(change_id), "diff")
        assert llm_calls == 2
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #165: Notification outbox fences duplicates on final attempt & stale workers
# ---------------------------------------------------------------------------


def test_outbox_duplicate_on_final_attempt_does_not_abort_and_stale_worker_is_fenced(
    monkeypatch,
) -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Outbox Fence WS")
            db.add(ws)
            db.flush()
            ch = NotificationChannel(
                workspace_id=ws.id,
                type="slack",
                address="https://hooks.slack.com/services/T0/B0/XX",
                enabled=True,
            )
            db.add(ch)
            db.flush()
            outbox = NotificationOutbox(
                workspace_id=ws.id,
                channel_id=ch.id,
                payload={"kind": "change", "monitor_name": "Site", "_quota_reserved": True},
                status=OutboxStatus.PENDING.value,
                attempts=notif_worker.OUTBOX_MAX_ATTEMPTS - 1,
                idempotency_key=f"fence-final:{uuid.uuid4()}",
            )
            db.add(outbox)
            db.commit()
            ws_id, ch_id, outbox_id = ws.id, ch.id, outbox.id

        monkeypatch.setattr(notif_worker, "SessionLocal", factory)

        def _send_with_concurrent_dup(*_a, **_k):
            # While attempt 6 is PROCESSING, a duplicate delivery arrives.
            notif_worker.deliver_outbox_message.fn(str(outbox_id))
            with factory() as check_db:
                mid = check_db.get(NotificationOutbox, outbox_id)
                assert mid is not None
                assert mid.status == OutboxStatus.PROCESSING.value
            return "slack"

        monkeypatch.setattr(notif_worker, "_send_slack", _send_with_concurrent_dup)
        notif_worker.deliver_outbox_message.fn(str(outbox_id))

        with factory() as db:
            row = db.get(NotificationOutbox, outbox_id)
            assert row is not None
            assert row.status == OutboxStatus.SENT.value
            deliveries = db.scalars(
                select(NotificationDelivery).where(NotificationDelivery.outbox_id == outbox_id)
            ).all()
            assert len(deliveries) == 1

        # Stale worker resuming after row was already SENT must not overwrite SENT -> PENDING.
        with factory() as db:
            outbox2 = NotificationOutbox(
                workspace_id=ws_id,
                channel_id=ch_id,
                payload={"kind": "change", "monitor_name": "Site", "_quota_reserved": True},
                status=OutboxStatus.PENDING.value,
                attempts=0,
                idempotency_key=f"fence-stale:{uuid.uuid4()}",
            )
            db.add(outbox2)
            db.commit()
            outbox2_id = outbox2.id

        def _stalled_send_then_fail(*_a, **_k):
            # Simulate reaper + second worker delivering SENT while first worker stalled.
            with factory() as race_db:
                r = race_db.get(NotificationOutbox, outbox2_id)
                assert r is not None
                r.status = OutboxStatus.SENT.value
                r.attempts = 2
                race_db.commit()
            raise RuntimeError("stalled transport error")

        monkeypatch.setattr(notif_worker, "_send_slack", _stalled_send_then_fail)
        # Must NOT re-raise and must NOT overwrite SENT -> PENDING.
        notif_worker.deliver_outbox_message.fn(str(outbox2_id))
        with factory() as db:
            row2 = db.get(NotificationOutbox, outbox2_id)
            assert row2 is not None
            assert row2.status == OutboxStatus.SENT.value
    finally:
        engine.dispose()


def test_outbox_reaper_respects_batch_limit_and_null_updated_at(monkeypatch) -> None:
    engine, factory = sqlite_session_factory()
    try:
        sent: list[str] = []
        monkeypatch.setattr(notif_worker.deliver_outbox_message, "send", sent.append)
        monkeypatch.setattr(notif_worker, "OUTBOX_REAP_BATCH_SIZE", 2)
        old = datetime.now(UTC) - timedelta(minutes=30)
        with factory() as db:
            ws = Workspace(name="Reap Limit WS")
            db.add(ws)
            db.flush()
            ch = NotificationChannel(
                workspace_id=ws.id, type="email", address="a@example.com", enabled=True
            )
            db.add(ch)
            db.flush()
            for i in range(4):
                db.add(
                    NotificationOutbox(
                        workspace_id=ws.id,
                        channel_id=ch.id,
                        payload={"kind": "change"},
                        status=OutboxStatus.PROCESSING.value,
                        attempts=1,
                        available_at=old,
                        created_at=old + timedelta(seconds=i),
                        updated_at=old + timedelta(seconds=i),
                        idempotency_key=f"null-upd:{i}:{uuid.uuid4()}",
                    )
                )
            db.commit()
            reaped = notif_worker.reap_stuck_outbox_messages(db, older_than_seconds=600)
            assert reaped == 2
            assert len(sent) == 2

        # Also verify legacy rows with updated_at=None compile with IS NULL fence.
        null_row = SimpleNamespace(
            id=uuid.uuid4(),
            status=OutboxStatus.PROCESSING.value,
            attempts=1,
            updated_at=None,
            created_at=old,
            last_error=None,
        )
        executed_sql: list[str] = []

        class _FakeNullDB:
            def scalars(self, _stmt):
                return SimpleNamespace(all=lambda: [null_row])

            def execute(self, stmt):
                executed_sql.append(str(stmt))
                return SimpleNamespace(rowcount=1)

            def commit(self):
                pass

        assert notif_worker.reap_stuck_outbox_messages(_FakeNullDB(), older_than_seconds=600) == 1
        assert any("updated_at IS NULL" in sql for sql in executed_sql)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #166: Pre-auth IP rate limiting + JWKS timeout and negative-kid caching
# ---------------------------------------------------------------------------


def test_pre_auth_ip_limit_throttles_bogus_tokens_before_db_or_jwks(monkeypatch) -> None:
    lookup_calls = 0

    def _fake_lookup(db, raw):
        nonlocal lookup_calls
        lookup_calls += 1
        return None

    monkeypatch.setattr("app.services.api_keys.lookup_api_key", _fake_lookup)
    monkeypatch.setattr(
        "app.db.SessionLocal", lambda: SimpleNamespace(rollback=lambda: None, close=lambda: None)
    )

    test_app = FastAPI()
    test_app.state.limiter = Limiter(key_func=rate_limit._key_func, default_limits=["1000/minute"])
    test_app.add_exception_handler(
        RateLimitExceeded,
        rate_limit.rate_limit_exceeded_handler,  # type: ignore[arg-type]
    )
    test_app.add_middleware(SlowAPIMiddleware)
    test_app.middleware("http")(main_module._rate_limit_principal_middleware)

    @test_app.get("/protected")
    def protected(_p: AuthPrincipal = Depends(get_current_principal)):
        return {"ok": True}

    # Isolate pre-auth storage for this test IP.
    test_ip = f"198.51.100.{uuid.uuid4().int % 200 + 1}"
    with TestClient(test_app, client=(test_ip, 1234)) as client:
        for _ in range(20):
            r = client.get("/protected", headers={"Authorization": "Bearer mtw_bogus_key"})
            assert r.status_code == 401
        r_blocked = client.get("/protected", headers={"Authorization": "Bearer mtw_bogus_key"})
        assert r_blocked.status_code == 429
    # Exactly 20 DB lookups occurred; the 21st request was blocked pre-auth.
    assert lookup_calls == 20


def test_verify_clerk_token_negative_caches_unknown_kid() -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app import auth as auth_mod

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bogus_kid = f"bogus-kid-{uuid.uuid4()}"
    token = jwt.encode(
        {"sub": "u1", "exp": int(time.time()) + 600},
        private_key,
        algorithm="RS256",
        headers={"kid": bogus_kid},
    )
    jwks_calls = 0

    class _FakeJWKClient:
        def get_signing_key_from_jwt(self, _tok: str):
            nonlocal jwks_calls
            jwks_calls += 1
            raise jwt.PyJWKClientError("kid not found")

    settings = Settings(
        clerk_jwks_url="https://clerk.example.test/.well-known/jwks.json",
        clerk_issuer="https://clerk.example.test",
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(auth_mod, "_get_jwks_client", lambda _s: _FakeJWKClient())
        for _ in range(5):
            with pytest.raises(HTTPException) as exc:
                verify_clerk_token(token, settings)
            assert exc.value.status_code == 401
    assert jwks_calls == 1


# ---------------------------------------------------------------------------
# #167: Bounded outbound response bodies, IP cap, and shared deadline
# ---------------------------------------------------------------------------


def test_pinned_post_and_fetcher_cap_ips_enforce_deadline_and_bound_bodies(monkeypatch) -> None:
    attempted_ips: list[str] = []

    class _ConnectFailTransport(httpx.HTTPTransport):
        def __init__(self, *, pinned_ip: str, server_hostname: str, **kw) -> None:
            attempted_ips.append(pinned_ip)
            super().__init__(**kw)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr("app.security.ssrf.PinnedIPTransport", _ConnectFailTransport)
    monkeypatch.setattr("app.services.fetcher.PinnedIPTransport", _ConnectFailTransport)
    many_ips = [f"93.184.216.{i}" for i in range(1, 20)]
    monkeypatch.setattr("app.security.ssrf.resolve_and_validate", lambda url, **k: many_ips)
    monkeypatch.setattr("app.services.fetcher.resolve_and_validate", lambda url, **k: many_ips)

    with pytest.raises(httpx.ConnectError):
        pinned_post("https://example.com/hook", payload={"x": 1}, timeout=5.0)
    assert len(attempted_ips) == MAX_PINNED_CONNECT_IPS

    attempted_ips.clear()
    with pytest.raises(fetcher_svc.FetchError):
        with fetcher_svc._pinned_stream(
            "https://example.com/page",
            timeout=httpx.Timeout(5.0, connect=5.0),
            headers={},
        ):
            pass
    assert len(attempted_ips) == MAX_PINNED_CONNECT_IPS

    # Bounded streaming body test for pinned_post (truncate_on_limit=True vs False).
    class _StreamResp:
        status_code = 500
        headers = {"content-type": "text/plain"}
        request = httpx.Request("POST", "https://example.com/hook")

        def iter_bytes(self):
            for _ in range(10):
                yield b"A" * 100

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _StreamClient:
        def __init__(self, *a, **kw) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method: str, url: str, **kw):
            return _StreamResp()

    monkeypatch.setattr(
        "app.security.ssrf.resolve_and_validate", lambda url, **k: ["93.184.216.34"]
    )
    trunc = pinned_post(
        "https://example.com/hook",
        payload={"ok": True},
        max_response_bytes=250,
        truncate_on_limit=True,
        client_cls=_StreamClient,  # type: ignore[arg-type]
    )
    assert len(trunc.content) == 250

    with pytest.raises(httpx.ReadError):
        pinned_post(
            "https://example.com/hook",
            payload={"ok": True},
            max_response_bytes=250,
            truncate_on_limit=False,
            client_cls=_StreamClient,  # type: ignore[arg-type]
        )

    # Webhook delivery truncates multi-MB error body instead of OOMing and caps IPs.
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="WH Cap WS")
            db.add(ws)
            db.flush()
            ep = webhook_svc.WebhookEndpoint(
                workspace_id=ws.id,
                url="https://example.com/hook",
                secret="sec",
                enabled=True,
            )
            db.add(ep)
            db.flush()
            delivery = webhook_svc.WebhookDelivery(
                endpoint_id=ep.id,
                workspace_id=ws.id,
                event_type="change.detected",
                payload={"id": "1"},
                status="pending",
                attempts=0,
                idempotency_key=f"wh-cap:{uuid.uuid4()}",
            )
            db.add(delivery)
            db.commit()
            delivery_id = delivery.id

        class _HugeWebhookResp:
            status_code = 410
            headers = {"content-type": "text/plain"}
            request = httpx.Request("POST", "https://example.com/hook")

            def iter_bytes(self):
                for _ in range(200):
                    yield b"Z" * 1024  # 200 KB > 64 KB cap

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _HugeWebhookClient:
            def __init__(self, *a, **kw) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def stream(self, method: str, url: str, **kw):
                return _HugeWebhookResp()

        monkeypatch.setattr(
            webhook_svc,
            "validate_url_for_fetch",
            lambda url, resolve_dns=True: SimpleNamespace(
                url=url, hostname="example.com", resolved_ips=many_ips
            ),
        )
        monkeypatch.setattr(webhook_svc.httpx, "Client", _HugeWebhookClient)
        with factory() as db:
            webhook_svc.deliver_webhook(db, delivery_id)
            row = db.get(webhook_svc.WebhookDelivery, delivery_id)
            assert row is not None
            assert row.status == "failed"
            assert row.last_error is not None
            assert len(row.last_error) <= 600
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #168: Share link RBAC, default/max expiry, creator-revoke, and per-monitor cap
# ---------------------------------------------------------------------------


def test_share_links_enforce_admin_create_expiry_cap_and_creator_revoke() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            admin = User(clerk_user_id="sl_adm", email="adm@example.com")
            member1 = User(clerk_user_id="sl_m1", email="m1@example.com")
            member2 = User(clerk_user_id="sl_m2", email="m2@example.com")
            ws = Workspace(name="Share Policy WS")
            db.add_all([admin, member1, member2, ws])
            db.flush()
            db.add_all(
                [
                    WorkspaceMember(workspace_id=ws.id, user_id=admin.id, role="admin"),
                    WorkspaceMember(workspace_id=ws.id, user_id=member1.id, role="member"),
                    WorkspaceMember(workspace_id=ws.id, user_id=member2.id, role="member"),
                ]
            )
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
            db.commit()
            ws_id, mon_id = ws.id, mon.id
            admin_id, m1_id, m2_id = admin.id, member1.id, member2.id

        active_user_id = m1_id

        def _override_db():
            with factory() as session:
                yield session

        def _override_principal(db=Depends(get_db)):
            u = db.get(User, active_user_id)
            return AuthPrincipal(user=u, is_internal=False, email=u.email)

        main_module.app.dependency_overrides[get_db] = _override_db
        main_module.app.dependency_overrides[get_current_principal] = _override_principal
        try:
            with TestClient(main_module.app) as client:
                # Member cannot create share link (403).
                r_mem = client.post(
                    f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links",
                    json={},
                )
                assert r_mem.status_code == 403

                # Max expiry > 90 days rejected by schema (422).
                active_user_id = admin_id
                r_max = client.post(
                    f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links",
                    json={"expires_days": 91},
                )
                assert r_max.status_code == 422

                # Default & explicit null both produce a bounded expiry (never permanent).
                r_null = client.post(
                    f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links",
                    json={"expires_days": None},
                )
                assert r_null.status_code == 201
                assert r_null.json()["expires_at"] is not None

                # Cap active share links per monitor at MAX_ACTIVE_SHARE_LINKS_PER_MONITOR.
                for _ in range(sharing.MAX_ACTIVE_SHARE_LINKS_PER_MONITOR - 1):
                    r_n = client.post(
                        f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links",
                        json={},
                    )
                    assert r_n.status_code == 201
                r_cap = client.post(
                    f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links",
                    json={},
                )
                assert r_cap.status_code == 409

                # Creator (even if later demoted to member) can revoke their own link;
                # another member gets 403.
                with factory() as db:
                    creator_link = ShareLink(
                        workspace_id=ws_id,
                        monitor_id=mon_id,
                        token_hash=hash_token("creator_tok"),
                        token_prefix="creat_",
                        created_by_user_id=m1_id,
                        enabled=True,
                        expires_at=datetime.now(UTC) + timedelta(days=7),
                    )
                    db.add(creator_link)
                    db.commit()
                    creator_link_id = creator_link.id

                active_user_id = m2_id
                assert (
                    client.delete(
                        f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links/{creator_link_id}"
                    ).status_code
                    == 403
                )
                active_user_id = m1_id
                assert (
                    client.delete(
                        f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links/{creator_link_id}"
                    ).status_code
                    == 204
                )
        finally:
            main_module.app.dependency_overrides.pop(get_db, None)
            main_module.app.dependency_overrides.pop(get_current_principal, None)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# #169: Low-severity cleanups (SECRET_KEY length, schema caps, port SSRF,
#       API-key rate-limit bucket, viewer value-history read-only, invite role)
# ---------------------------------------------------------------------------


def test_secret_key_empty_or_short_rejected_outside_dev(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    for bad_key in ("", "   ", "too-short-secret"):
        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.setenv("SECRET_KEY", bad_key)
        monkeypatch.setenv("INTERNAL_API_TOKEN", "prod-internal-token-valid-value")
        get_settings.cache_clear()
        try:
            with pytest.raises(RuntimeError, match="32 characters"):
                get_settings()
        finally:
            get_settings.cache_clear()


def test_alert_config_allowlist_and_tag_length_and_body_size_limits() -> None:
    with pytest.raises(ValidationError, match="Unsupported alert_config keys"):
        MonitorCreate(
            name="M",
            url="https://example.com",
            alert_config={"unknown_blob": "x" * 100},
        )
    with pytest.raises(ValidationError, match="at most 64 characters"):
        MonitorCreate(
            name="M",
            url="https://example.com",
            tags=["x" * 65],
        )
    with pytest.raises(ValidationError, match="Unsupported alert_config keys"):
        MonitorUpdate(alert_config={"extra": 1})

    with TestClient(main_module.app) as client:
        r_413 = client.post(
            "/ready",
            content=b"x" * (4 * 1024 * 1024 + 1),
        )
        assert r_413.status_code == 413


def test_malformed_url_port_raises_ssrf_error_instead_of_value_error() -> None:
    with pytest.raises(SSRFError) as exc:
        validate_url_for_fetch("https://example.com:99999/", resolve_dns=False)
    assert exc.value.code == "invalid_url"


def test_api_key_rate_limit_key_is_always_workspace_scoped() -> None:
    ws_id = uuid.uuid4()
    user_id = uuid.uuid4()
    req_without_user = make_request()
    req_without_user.state.auth_principal = AuthPrincipal(
        user=None,
        is_internal=False,
        api_key_workspace_id=ws_id,
        api_key_user_id=user_id,
    )
    req_with_user = make_request()
    req_with_user.state.auth_principal = AuthPrincipal(
        user=SimpleNamespace(id=user_id),  # type: ignore[arg-type]
        is_internal=False,
        api_key_workspace_id=ws_id,
        api_key_user_id=user_id,
    )
    assert rate_limit._key_func(req_without_user) == f"apikey:{ws_id}"
    assert rate_limit._key_func(req_with_user) == f"apikey:{ws_id}"


def test_viewer_value_history_does_not_write_to_db() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            viewer = User(clerk_user_id="vh_view", email="vh@example.com")
            ws = Workspace(name="VH WS")
            db.add_all([viewer, ws])
            db.flush()
            db.add(WorkspaceMember(workspace_id=ws.id, user_id=viewer.id, role="viewer"))
            mon = Monitor(
                workspace_id=ws.id,
                name="Price",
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
                content_hash="h1",
                normalized_text="USD 42.50",
                parsed_value=None,
                parsed_value_mode=None,
            )
            db.add(snap)
            db.commit()
            ws_id, mon_id, snap_id, viewer_id = ws.id, mon.id, snap.id, viewer.id

        def _override_db():
            with factory() as session:
                yield session

        def _override_principal(db=Depends(get_db)):
            u = db.get(User, viewer_id)
            return AuthPrincipal(user=u, is_internal=False, email=u.email)

        main_module.app.dependency_overrides[get_db] = _override_db
        main_module.app.dependency_overrides[get_current_principal] = _override_principal
        try:
            with TestClient(main_module.app) as client:
                r = client.get(f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/value-history")
                assert r.status_code == 200
                assert [p["value"] for p in r.json()["points"]] == [42.5]
        finally:
            main_module.app.dependency_overrides.pop(get_db, None)
            main_module.app.dependency_overrides.pop(get_current_principal, None)

        with factory() as db:
            refreshed = db.get(Snapshot, snap_id)
            assert refreshed is not None
            assert refreshed.parsed_value is None
            assert refreshed.parsed_value_mode is None
    finally:
        engine.dispose()


def test_redeem_invite_existing_member_reports_actual_membership_role() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            user = User(clerk_user_id="inv_u", email="inv@example.com")
            ws = Workspace(name="Invite WS")
            db.add_all([user, ws])
            db.flush()
            db.add(WorkspaceMember(workspace_id=ws.id, user_id=user.id, role="viewer"))
            db.add(
                WorkspaceInvite(
                    workspace_id=ws.id,
                    token_hash=hash_token("admin_invite_tok"),
                    token_prefix="admin_in",
                    role="admin",
                    max_uses=5,
                )
            )
            db.commit()
            principal = AuthPrincipal(user=user, is_internal=False, email=user.email)
            out = sharing.redeem_invite.__wrapped__(  # type: ignore[attr-defined]
                make_request(),
                "admin_invite_tok",
                db,
                principal,
            )
            assert out.role == "viewer"
    finally:
        engine.dispose()


def test_monitors_router_has_no_unused_import_regressions() -> None:
    assert monitors.value_history is not None
