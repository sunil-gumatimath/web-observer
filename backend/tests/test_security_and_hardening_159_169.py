"""Regression tests for security, concurrency, and hardening issues #159-#169."""

from __future__ import annotations

import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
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
from app.auth import AuthPrincipal, get_current_principal
from app.config import get_settings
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
from app.routers import enterprise, notifications, sharing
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
                ("https://example.com/app.js", "fulfill"),
                ("https://example.com:8443/secret", "abort"),
                ("http://example.com/downgrade", "abort"),
                ("http://169.254.169.254/latest", "abort"),
            ]:
                outcomes: list[str] = []
                route_obj = SimpleNamespace(
                    continue_=lambda o=outcomes: o.append("continue"),
                    fulfill=lambda o=outcomes, **_kw: o.append("fulfill"),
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

    from contextlib import contextmanager

    @contextmanager
    def _fake_stream(url, **_kw):
        yield SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/javascript"},
            iter_bytes=lambda: iter([b"console.log(1)"]),
            iter_raw=lambda: iter([b"console.log(1)"]),
        )

    fake_sync = SimpleNamespace(TimeoutError=TimeoutError, sync_playwright=lambda: _FakePW())
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync)
    monkeypatch.setattr(bf, "_pinned_stream", _fake_stream)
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
            owner = User(github_user_id="u_owner", email="owner@example.com")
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
            owner = User(github_user_id="u_own", email="own@example.com")
            admin_user = User(github_user_id="u_adm", email="adm@example.com")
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
                # While creator is admin, key can list invites (admin route)...
                r_ok = client.get(
                    f"/api/v1/workspaces/{ws_id}/invites",
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_ok.status_code == 200

                # ...but an API key must never mint an invite (#180): redeeming it
                # with a GitHub account would create a permanent human admin.
                r_invite = client.post(
                    f"/api/v1/workspaces/{ws_id}/invites",
                    json={"role": "admin", "expires_days": 7, "max_uses": 1},
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                assert r_invite.status_code == 403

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
            admin = User(github_user_id="nc_adm", email="adm@example.com")
            member = User(github_user_id="nc_mem", email="mem@example.com")
            viewer = User(github_user_id="nc_view", email="view@example.com")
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
            ch_email = NotificationChannel(
                workspace_id=ws.id,
                type="email",
                address="alerts@example.com",
                enabled=True,
            )
            db.add_all([ch1, ch2, ch_email])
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
                assert "alerts@example.com" not in addrs
                assert any(item["address"].endswith("@example.com") for item in r_view.json())

                # Member cannot create, patch, delete, or test channels.
                active_user_id = member_id
                r_monitor = client.post(
                    f"/api/v1/workspaces/{ws_id}/monitors",
                    json={
                        "name": "Member email monitor",
                        "url": "https://example.com",
                        "notification_email": "member-alert@example.com",
                    },
                )
                assert r_monitor.status_code == 403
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

    # Inject an isolated in-memory pre-auth limiter so process-global counters
    # never bleed across retries, and pin a deterministic client IP.
    from limits.storage import MemoryStorage
    from limits.strategies import FixedWindowRateLimiter

    fresh_pre_auth_limiter = FixedWindowRateLimiter(MemoryStorage())
    monkeypatch.setattr(rate_limit, "_pre_auth_memory_limiter", fresh_pre_auth_limiter)
    monkeypatch.setattr(rate_limit, "_get_pre_auth_limiter", lambda: fresh_pre_auth_limiter)
    test_ip = "198.51.100.42"
    with TestClient(test_app, client=(test_ip, 1234)) as client:
        for _ in range(20):
            r = client.get("/protected", headers={"Authorization": "Bearer mtw_bogus_key"})
            assert r.status_code == 401
        r_blocked = client.get("/protected", headers={"Authorization": "Bearer mtw_bogus_key"})
        assert r_blocked.status_code == 429
    # Exactly 20 DB lookups occurred; the 21st request was blocked pre-auth.
    assert lookup_calls == 20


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
            admin = User(github_user_id="sl_adm", email="adm@example.com")
            member1 = User(github_user_id="sl_m1", email="m1@example.com")
            member2 = User(github_user_id="sl_m2", email="m2@example.com")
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
                listed = client.get(f"/api/v1/workspaces/{ws_id}/monitors/{mon_id}/share-links")
                assert listed.status_code == 200
                by_id = {row["id"]: row for row in listed.json()}
                assert by_id[str(creator_link_id)]["created_by_user_id"] == str(m1_id)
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
        monkeypatch.setenv("INTERNAL_API_TOKEN", "prod-internal-token-valid-value-01")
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
            viewer = User(github_user_id="vh_view", email="vh@example.com")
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
            user = User(github_user_id="inv_u", email="inv@example.com")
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
                    expires_at=datetime.now(UTC) + timedelta(days=1),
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


# ---------------------------------------------------------------------------
# CodeRabbit review hardening regressions
# ---------------------------------------------------------------------------


def test_previous_secret_key_supports_rotation_across_crypto_api_keys_and_tokens(
    monkeypatch, tmp_path
) -> None:
    from cryptography.fernet import Fernet

    from app.services import api_keys as api_keys_svc
    from app.services import crypto as crypto_svc
    from app.services import tokens as tokens_svc

    monkeypatch.chdir(tmp_path)
    old_short_key = "old-aaaaaaaaaaaaaaaaaaaa"
    new_long_key = "new-aaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("SECRET_KEY", old_short_key)
    monkeypatch.delenv("PREVIOUS_SECRET_KEY", raising=False)
    get_settings.cache_clear()

    engine, factory = sqlite_session_factory()
    try:
        v2_cipher = crypto_svc.encrypt_secret("secret-webhook-val")
        v1_cipher = (
            "enc:v1:" + Fernet(crypto_svc._v1_key(old_short_key)).encrypt(b"legacy-v1-val").decode()
        )
        old_tok_v2 = tokens_svc.hash_token("share_tok_abc")
        old_tok_v1 = tokens_svc.legacy_hmac_hash_token("share_tok_abc")

        with factory() as db:
            ws = Workspace(name="Rotation WS")
            db.add(ws)
            db.flush()
            _key_row, raw_key = create_api_key(
                db, workspace_id=ws.id, name="legacy-key", created_by=None, role="admin"
            )
            db.commit()

        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.setenv("SECRET_KEY", new_long_key)
        monkeypatch.setenv("PREVIOUS_SECRET_KEY", old_short_key)
        monkeypatch.setenv("INTERNAL_API_TOKEN", "prod-internal-token-valid-value-01")
        monkeypatch.setenv("FRONTEND_URL", "https://app.example.com")
        monkeypatch.setenv("GITHUB_CLIENT_ID", "gh-id")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "gh-secret")
        get_settings.cache_clear()

        rotated_settings = get_settings()
        assert rotated_settings.secret_key == new_long_key
        assert rotated_settings.previous_secret_key == old_short_key

        assert crypto_svc.decrypt_secret(v2_cipher) == "secret-webhook-val"
        assert crypto_svc.decrypt_secret(v1_cipher) == "legacy-v1-val"
        assert old_tok_v2 in tokens_svc.candidate_hashes("share_tok_abc")
        assert old_tok_v1 in tokens_svc.candidate_hashes("share_tok_abc")

        with factory() as db:
            found = api_keys_svc.lookup_api_key(db, raw_key)
            assert found is not None
            assert found[1].name == "Rotation WS"
    finally:
        get_settings.cache_clear()
        engine.dispose()


def test_streamed_oversized_body_returns_413_and_bulk_import_allows_larger_batches(
    monkeypatch,
) -> None:
    def _chunked_body_gen():
        chunk = b"x" * (512 * 1024)
        for _ in range(9):  # 4.5 MiB without Content-Length
            yield chunk

    with TestClient(main_module.app) as client:
        r_stream = client.post(
            "/api/v1/workspaces",
            content=_chunked_body_gen(),
            headers={"Content-Type": "application/json"},
        )
        assert r_stream.status_code == 413

    # Verify import routes admit batches up to 16 MiB instead of returning 413 at 4 MiB.
    scope_ok = {
        "type": "http",
        "method": "POST",
        "path": f"/api/v1/workspaces/{uuid.uuid4()}/monitors/import",
    }
    scope_other = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/workspaces",
    }
    mw = main_module._MaxRequestBodyMiddleware(lambda *_a: None)
    assert mw._limit_for_scope(scope_ok) == main_module._IMPORT_MAX_BODY_BYTES
    assert mw._limit_for_scope(scope_other) == main_module._DEFAULT_MAX_BODY_BYTES

    # Declare 5 MiB Content-Length on import path -> passes _MaxRequestBodyMiddleware (not 413).
    async def _run_asgi(path: str, declared_len: int) -> int:
        sent_statuses: list[int] = []

        async def _inner_app(_scope, _receive, _send):
            await _send({"type": "http.response.start", "status": 202, "headers": []})
            await _send({"type": "http.response.body", "body": b"{}"})

        async def _send(msg):
            if msg["type"] == "http.response.start":
                sent_statuses.append(msg["status"])

        async def _receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        wrapped = main_module._MaxRequestBodyMiddleware(_inner_app)
        await wrapped(
            {
                "type": "http",
                "method": "POST",
                "path": path,
                "headers": [(b"content-length", str(declared_len).encode("ascii"))],
            },
            _receive,
            _send,
        )
        return sent_statuses[0]

    import asyncio

    ws_id = uuid.uuid4()
    assert (
        asyncio.run(_run_asgi(f"/api/v1/workspaces/{ws_id}/monitors/import", 5 * 1024 * 1024))
        == 202
    )
    assert (
        asyncio.run(_run_asgi(f"/api/v1/workspaces/{ws_id}/monitors/import", 17 * 1024 * 1024))
        == 413
    )
    assert asyncio.run(_run_asgi("/api/v1/workspaces", 5 * 1024 * 1024)) == 413


def test_create_api_key_rechecks_membership_under_workspace_lock() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            owner = User(github_user_id="lock_own", email="lock_own@example.com")
            admin = User(github_user_id="lock_adm", email="lock_adm@example.com")
            ws = Workspace(name="Lock WS")
            db.add_all([owner, admin, ws])
            db.flush()
            db.add_all(
                [
                    WorkspaceMember(workspace_id=ws.id, user_id=owner.id, role="owner"),
                    WorkspaceMember(workspace_id=ws.id, user_id=admin.id, role="admin"),
                ]
            )
            db.commit()
            ws_id, owner_id, admin_id = ws.id, owner.id, admin.id

        with factory() as db:
            owner_principal = AuthPrincipal(
                user=db.get(User, owner_id), is_internal=False, email="lock_own@example.com"
            )
            ws_obj = db.get(Workspace, ws_id)
            assert ws_obj is not None
            enterprise.remove_member(ws_id, admin_id, db, owner_principal, ws_obj)

        with factory() as db:
            admin_principal = AuthPrincipal(
                user=db.get(User, admin_id), is_internal=False, email="lock_adm@example.com"
            )
            ws_obj = db.get(Workspace, ws_id)
            assert ws_obj is not None
            from fastapi import Response

            with pytest.raises(HTTPException) as exc:
                enterprise.create_key(
                    ws_id,
                    enterprise.ApiKeyCreate(name="after-removal", role="admin"),
                    Response(),
                    db,
                    admin_principal,
                    ws_obj,
                )
            assert exc.value.status_code == 404
    finally:
        engine.dispose()


def test_notification_channel_unique_constraint_enforces_409_on_patch_integrity_error(
    monkeypatch,
) -> None:
    from sqlalchemy.exc import IntegrityError

    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            admin = User(github_user_id="nc_own", email="nc_own@example.com")
            ws = Workspace(name="NC Unique WS")
            db.add_all([admin, ws])
            db.flush()
            db.add(WorkspaceMember(workspace_id=ws.id, user_id=admin.id, role="admin"))
            c1 = NotificationChannel(
                workspace_id=ws.id, type="email", address="one@example.com", enabled=True
            )
            c2 = NotificationChannel(
                workspace_id=ws.id, type="email", address="two@example.com", enabled=True
            )
            db.add_all([c1, c2])
            db.commit()
            ws_id, c2_id = ws.id, c2.id
            principal = AuthPrincipal(user=admin, is_internal=False, email=admin.email)

            def _raise_integrity() -> None:
                raise IntegrityError("UPDATE notification_channels", {}, Exception("unique"))

            rolled_back = False
            orig_rollback = db.rollback

            def _spy_rollback() -> None:
                nonlocal rolled_back
                rolled_back = True
                orig_rollback()

            monkeypatch.setattr(db, "commit", _raise_integrity)
            monkeypatch.setattr(db, "rollback", _spy_rollback)
            with pytest.raises(HTTPException) as exc:
                notifications.update_notification_channel(
                    ws_id,
                    c2_id,
                    notifications.NotificationChannelUpdate(address="three@example.com"),
                    db,
                    principal,
                    ws,
                )
            assert exc.value.status_code == 409
            assert rolled_back is True
    finally:
        engine.dispose()


def test_pinned_post_strips_content_encoding_and_decodes_gzip_response(monkeypatch) -> None:
    import gzip

    from app.services import ai_summary, typesafe_decisions

    payload_bytes = b'{"ok": true, "n": 1}'
    gzip_bytes = gzip.compress(payload_bytes)

    class _GzipTransport(httpx.HTTPTransport):
        def __init__(self, *, pinned_ip: str, server_hostname: str, **kw) -> None:
            super().__init__(**kw)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status_code=200,
                headers={
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                    "Transfer-Encoding": "chunked",
                },
                content=gzip_bytes,
                request=request,
            )

    monkeypatch.setattr("app.security.ssrf.PinnedIPTransport", _GzipTransport)
    monkeypatch.setattr(
        "app.security.ssrf.resolve_and_validate", lambda url, **k: ["93.184.216.34"]
    )
    resp = pinned_post("https://example.com/hook", payload={"hello": "world"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "n": 1}
    assert "content-encoding" not in resp.headers
    assert "transfer-encoding" not in resp.headers
    assert resp.headers["content-length"] == str(len(payload_bytes))

    # AI consumers opt into explicit response bounds.
    seen_limits: list[int | None] = []

    def _capture_pinned_post(url, **kw):
        seen_limits.append(kw.get("max_response_bytes"))
        return httpx.Response(200, json={"summary": "ok"})

    monkeypatch.setattr("app.security.ssrf.pinned_post", _capture_pinned_post)
    monkeypatch.setattr(typesafe_decisions, "pinned_post", _capture_pinned_post)
    ai_summary._pinned_post("https://example.com/llm", headers={}, payload={}, timeout=5.0)
    typesafe_decisions._pinned_post(
        "https://example.com/typesafe", headers={}, payload={}, timeout=5.0
    )
    assert seen_limits == [5_000_000, 2_000_000]


def test_fetcher_pinned_stream_enforces_deadline_after_dns_resolution(monkeypatch) -> None:
    transport_created = False

    class _FailIfConnected(httpx.HTTPTransport):
        def __init__(self, **_kw) -> None:
            nonlocal transport_created
            transport_created = True
            super().__init__()

    clock = {"now": 100.0}

    def _resolve_with_slow_dns(_url: str, resolve_dns: bool = True):
        # Advance clock past the 1s fetch deadline while DNS runs.
        clock["now"] = 102.0
        return ["93.184.216.34"]

    monkeypatch.setattr("app.services.fetcher.time.perf_counter", lambda: clock["now"])
    monkeypatch.setattr("app.services.fetcher.resolve_and_validate", _resolve_with_slow_dns)
    monkeypatch.setattr("app.services.fetcher.PinnedIPTransport", _FailIfConnected)

    with pytest.raises(fetcher_svc.FetchError) as exc:
        with fetcher_svc._pinned_stream(
            "https://example.com/slow-dns",
            timeout=httpx.Timeout(1.0, connect=1.0),
            headers={},
        ):
            pass
    assert exc.value.code == "connection_timeout"
    assert transport_created is False


def test_ai_enrich_defers_active_claim_releases_on_timelimit_and_skips_active_in_recovery(
    monkeypatch,
) -> None:
    from dramatiq.middleware.time_limit import TimeLimitExceeded

    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="AI Lease WS")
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
                content_hash="h1",
                normalized_text="New text",
            )
            db.add(snap)
            db.flush()
            ev = ChangeEvent(
                workspace_id=ws.id,
                monitor_id=mon.id,
                new_snapshot_id=snap.id,
                new_hash="h1",
                diff_summary="Changed",
                ai_summary="Site: likely content change. Changed",
                ai_enrichment_pending=True,
                ai_enrichment_claimed_at=datetime.now(UTC),
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
            db.add(ev)
            db.commit()
            ev_id = ev.id

        monkeypatch.setattr(ai_enrich, "SessionLocal", factory)
        monkeypatch.setattr(
            ai_enrich, "get_settings", lambda: SimpleNamespace(ai_summaries_enabled=True)
        )
        deferred: list[tuple[str, int]] = []
        monkeypatch.setattr(
            ai_enrich,
            "_defer_enrichment",
            lambda cid, diff_text, *, delay_ms: deferred.append((cid, delay_ms)),
        )

        # Fresh active claim causes retry to reschedule after lease instead of dropping work.
        ai_enrich.enrich_change_event.fn(str(ev_id), "diff")
        assert len(deferred) == 1
        assert deferred[0][0] == str(ev_id) and deferred[0][1] >= 1_000

        # Active claim must also block _recover_pending_enrichment under lock.
        with factory() as db:
            rec = ai_enrich._recover_pending_enrichment(
                db,
                ev_id,
                require_pending=True,
                claim_stale_before=datetime.now(UTC) - ai_enrich.AI_ENRICHMENT_CLAIM_TTL,
            )
            assert rec is None

        # Clear claim -> next run claims row and raises TimeLimitExceeded (BaseException).
        with factory() as db:
            row = db.get(ChangeEvent, ev_id)
            assert row is not None
            row.ai_enrichment_claimed_at = None
            db.commit()

        monkeypatch.setattr(ai_enrich, "workspace_llm_config", lambda w: {"api_key": "k"})
        monkeypatch.setattr("app.services.usage.assert_can_use_ai", lambda db, w: None)
        monkeypatch.setattr(
            "app.services.ai_summary.enrich_change",
            lambda **_kw: (_ for _ in ()).throw(TimeLimitExceeded("actor time limit exceeded")),
        )
        with pytest.raises(TimeLimitExceeded):
            ai_enrich.enrich_change_event.fn(str(ev_id), "diff")

        with factory() as db:
            after = db.get(ChangeEvent, ev_id)
            assert after is not None
            assert after.ai_enrichment_pending is True
            assert after.ai_enrichment_claimed_at is None
    finally:
        engine.dispose()


def test_outbox_finalizes_reaped_pending_if_same_attempts_but_rejects_newer_claim(
    monkeypatch,
) -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Reap Race WS")
            db.add(ws)
            db.flush()
            ch = NotificationChannel(
                workspace_id=ws.id,
                type="slack",
                address="https://hooks.slack.com/services/T1/B1/REAP1",
                enabled=True,
            )
            db.add(ch)
            db.flush()
            ob1 = NotificationOutbox(
                workspace_id=ws.id,
                channel_id=ch.id,
                payload={"kind": "change", "monitor_name": "Site", "_quota_reserved": True},
                status=OutboxStatus.PENDING.value,
                attempts=0,
                idempotency_key=f"reap-win:{uuid.uuid4()}",
            )
            ob2 = NotificationOutbox(
                workspace_id=ws.id,
                channel_id=ch.id,
                payload={"kind": "change", "monitor_name": "Site", "_quota_reserved": True},
                status=OutboxStatus.PENDING.value,
                attempts=0,
                idempotency_key=f"reap-lose:{uuid.uuid4()}",
            )
            db.add_all([ob1, ob2])
            db.commit()
            ob1_id, ob2_id = ob1.id, ob2.id

        monkeypatch.setattr(notif_worker, "SessionLocal", factory)

        # Case 1: Reaper reset status to PENDING without incrementing attempts -> SENT wins.
        def _send_reaped_no_new_claim(*_a, **_k):
            with factory() as race_db:
                r = race_db.get(NotificationOutbox, ob1_id)
                assert r is not None
                r.status = OutboxStatus.PENDING.value
                race_db.commit()
            return "msg-ok"

        monkeypatch.setattr(notif_worker, "_send_slack", _send_reaped_no_new_claim)
        notif_worker.deliver_outbox_message.fn(str(ob1_id))
        with factory() as db:
            r1 = db.get(NotificationOutbox, ob1_id)
            assert r1 is not None
            assert r1.status == OutboxStatus.SENT.value
            deliveries = db.scalars(
                select(NotificationDelivery).where(NotificationDelivery.outbox_id == ob1_id)
            ).all()
            assert len(deliveries) == 1

        # Case 2: Reaper reset AND newer worker claimed (attempts=2) -> stale worker fenced.
        def _send_reaped_with_new_claim(*_a, **_k):
            with factory() as race_db:
                r = race_db.get(NotificationOutbox, ob2_id)
                assert r is not None
                r.status = OutboxStatus.PENDING.value
                r.attempts = 2
                race_db.commit()
            return "msg-stale"

        monkeypatch.setattr(notif_worker, "_send_slack", _send_reaped_with_new_claim)
        notif_worker.deliver_outbox_message.fn(str(ob2_id))
        with factory() as db:
            deliveries2 = db.scalars(
                select(NotificationDelivery).where(NotificationDelivery.outbox_id == ob2_id)
            ).all()
            assert len(deliveries2) == 0
    finally:
        engine.dispose()


def test_verify_browser_navigation_origin_blocks_off_origin_redirects() -> None:
    redir_req = SimpleNamespace(
        url="http://169.254.169.254/latest/meta-data/",
        redirected_from=SimpleNamespace(url="https://example.com/start", redirected_from=None),
    )
    fake_page = SimpleNamespace(url="https://example.com/start")
    fake_resp = SimpleNamespace(request=redir_req)
    with pytest.raises(bf.FetchError) as exc:
        bf.verify_browser_navigation_origin(
            fake_page, fake_resp, pinned_url="https://example.com/start"
        )
    assert exc.value.code == "redirect_blocked"

    off_page = SimpleNamespace(url="https://evil.example.net/steal")
    with pytest.raises(bf.FetchError) as exc2:
        bf.verify_browser_navigation_origin(off_page, None, pinned_url="https://example.com/start")
    assert exc2.value.code == "redirect_blocked"


def test_fulfill_pinned_same_origin_route_uses_pinned_stream_and_caps_bytes(
    monkeypatch,
) -> None:
    from contextlib import contextmanager

    calls: list[dict[str, object]] = []
    consumed_chunks = 0
    stream_chunks: list[bytes] = [b"hello", b" ", b"world"]
    resp_spec: list[object] = [
        200,
        {"content-type": "text/plain", "set-cookie": "a=1"},
        stream_chunks,
    ]

    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str], chunks: list[bytes]):
            self.status_code = status_code
            self.headers = httpx.Headers(headers)
            self._chunks = chunks

        def iter_bytes(self):
            nonlocal consumed_chunks
            for c in self._chunks:
                consumed_chunks += 1
                yield c

        def iter_raw(self):
            return self.iter_bytes()

    @contextmanager
    def _fake_pinned_stream(url, *, timeout, headers, method="GET", content=None, deadline=None):
        calls.append({"url": url, "headers": dict(headers), "method": method})
        status, hdrs, chunks = resp_spec
        yield _FakeResp(status, hdrs, chunks)  # type: ignore[arg-type]

    monkeypatch.setattr(bf, "_pinned_stream", _fake_pinned_stream)
    monkeypatch.setattr(
        bf,
        "validate_url_for_fetch",
        lambda url, **k: SimpleNamespace(url=url, resolved_ips=["93.184.216.34"]),
    )

    events: list[tuple[str, dict[str, object]]] = []
    fake_route = SimpleNamespace(
        fetch=lambda **_k: (_ for _ in ()).throw(AssertionError("route.fetch must not be called")),
        abort=lambda: events.append(("abort", {})),
        fulfill=lambda **kw: events.append(("fulfill", kw)),
    )
    fake_req = SimpleNamespace(
        url="https://example.com/data",
        method="GET",
        resource_type="fetch",
        headers={"accept-encoding": "gzip, br", "x-test": "1"},
        is_navigation_request=lambda: False,
    )

    # 1. Valid response uses _pinned_stream and strips caller Accept-Encoding.
    bf.fulfill_pinned_same_origin_route(
        fake_route,
        fake_req,
        pinned_url="https://example.com/",
        max_response_bytes=32,
        deadline=bf.time.perf_counter() + 5.0,
        doc_redirects=[0],
        timeout_seconds=5.0,
    )
    assert len(calls) == 1
    assert calls[0]["headers"]["Accept-Encoding"] == "identity"  # type: ignore[index]
    assert events[-1][0] == "fulfill"
    assert events[-1][1]["body"] == b"hello world"

    # 2. Oversized streamed body without Content-Length aborts before reading remaining chunks.
    consumed_chunks = 0
    resp_spec[2] = [b"x" * 10, b"y" * 10, b"z" * 10]
    bf.fulfill_pinned_same_origin_route(
        fake_route,
        fake_req,
        pinned_url="https://example.com/",
        max_response_bytes=15,
        deadline=bf.time.perf_counter() + 5.0,
        doc_redirects=[0],
        timeout_seconds=5.0,
    )
    assert events[-1][0] == "abort"
    assert consumed_chunks == 2

    # 3. Document redirect returns validated 3xx instead of following silently.
    nav_req = SimpleNamespace(
        url="https://example.com/",
        method="GET",
        resource_type="document",
        headers={},
        is_navigation_request=lambda: True,
    )

    resp_spec[:] = [302, {"location": "/next"}, []]

    doc_redirects = [0]
    bf.fulfill_pinned_same_origin_route(
        fake_route,
        nav_req,
        pinned_url="https://example.com/",
        max_response_bytes=32,
        deadline=bf.time.perf_counter() + 5.0,
        doc_redirects=doc_redirects,
        timeout_seconds=5.0,
    )
    assert doc_redirects == [1]
    assert events[-1][0] == "fulfill"
    assert events[-1][1]["status"] == 302
    assert events[-1][1]["headers"]["location"] == "https://example.com/next"  # type: ignore[index]

    # 4. all_headers() forwards Cookie while stripping HTTP/2 pseudo-headers and Host.
    css_req = SimpleNamespace(
        url="https://example.com/style.css",
        method="GET",
        resource_type="stylesheet",
        headers={"accept-encoding": "gzip"},
        all_headers=lambda: {
            ":authority": "example.com",
            "host": "example.com",
            "cookie": "sid=abc",
            "accept-encoding": "gzip, br",
        },
        is_navigation_request=lambda: False,
        redirected_from=None,
    )
    resp_spec[:] = [302, {"location": "/assets/theme/style.css", "set-cookie": "theme=dark"}, []]
    bf.fulfill_pinned_same_origin_route(
        fake_route,
        css_req,
        pinned_url="https://example.com/",
        max_response_bytes=32,
        deadline=bf.time.perf_counter() + 5.0,
        doc_redirects=[0],
        timeout_seconds=5.0,
    )
    last_headers = calls[-1]["headers"]
    assert last_headers["cookie"] == "sid=abc"  # type: ignore[index]
    assert ":authority" not in last_headers  # type: ignore[operator]
    assert "host" not in last_headers  # type: ignore[operator]
    assert last_headers["Accept-Encoding"] == "identity"  # type: ignore[index]
    # Stylesheet redirect is returned to Chromium with Location and Set-Cookie intact.
    assert events[-1][0] == "fulfill"
    assert events[-1][1]["status"] == 302
    assert events[-1][1]["headers"]["location"] == "https://example.com/assets/theme/style.css"  # type: ignore[index]
    assert events[-1][1]["headers"]["set-cookie"] == "theme=dark"  # type: ignore[index]

    # 5. Subresource redirect chain exceeding _MAX_ROUTE_REDIRECTS aborts.
    chain = None
    for _ in range(bf._MAX_ROUTE_REDIRECTS):
        chain = SimpleNamespace(redirected_from=chain)
    loop_req = SimpleNamespace(
        url="https://example.com/style.css",
        method="GET",
        resource_type="stylesheet",
        headers={},
        is_navigation_request=lambda: False,
        redirected_from=chain,
    )
    bf.fulfill_pinned_same_origin_route(
        fake_route,
        loop_req,
        pinned_url="https://example.com/",
        max_response_bytes=32,
        deadline=bf.time.perf_counter() + 5.0,
        doc_redirects=[0],
        timeout_seconds=5.0,
    )
    assert events[-1][0] == "abort"
