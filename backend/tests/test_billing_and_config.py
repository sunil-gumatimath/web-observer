"""Tests for billing checkout/webhook (#124), Turnstile cleanup (#124), and config dead code (#127)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth import AuthPrincipal
from app.config import Settings
from app.db import get_db
from app.models.entities import Workspace
from app.routers import enterprise
from app.services.plans import PLANS, get_plan


def _make_stripe_sig(payload: bytes, secret: str, ts: int | None = None) -> str:
    timestamp = int(time.time()) if ts is None else ts
    signed = f"{timestamp}.".encode() + payload
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


class _FakeDb:
    def __init__(self, workspace=None) -> None:
        self.workspace = workspace
        self.commits = 0
        self.added: list[object] = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        pass

    def commit(self) -> None:
        self.commits += 1

    def get(self, model, pk):
        if self.workspace is not None and pk == self.workspace.id:
            return self.workspace
        return None

    def scalar(self, stmt):
        return self.workspace


def test_settings_removed_unused_clerk_secret_key() -> None:
    assert "clerk_secret_key" not in Settings.model_fields
    s = Settings()
    assert not hasattr(s, "clerk_secret_key")


def test_env_example_has_no_inert_turnstile_or_clerk_secret_key() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / ".env.example").read_text(encoding="utf-8")
    assert "TURNSTILE_SITEKEY" not in text
    assert "TURNSTILE_SECRET_KEY" not in text
    assert "CLERK_SECRET_KEY" not in text


def test_checkout_simulated_in_dev_without_stripe_key(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free", plan_status="active", stripe_customer_id=None)
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(app_env="development", stripe_secret_key=None),
    )

    res = enterprise.create_checkout(
        ws_id,
        enterprise.PlanCheckoutBody(plan="pro"),
        db,  # type: ignore[arg-type]
        principal,
        ws,  # type: ignore[arg-type]
    )
    assert res["mode"] == "simulated"
    assert ws.plan == "pro"
    assert ws.plan_status == "active"
    assert db.commits == 1


def test_checkout_fails_closed_outside_dev_without_stripe_key(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free", plan_status="active", stripe_customer_id=None)
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(app_env="production", stripe_secret_key=None),
    )

    with pytest.raises(HTTPException) as exc:
        enterprise.create_checkout(
            ws_id,
            enterprise.PlanCheckoutBody(plan="pro"),
            db,  # type: ignore[arg-type]
            principal,
            ws,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 501
    assert db.commits == 0


def test_checkout_fails_closed_when_webhook_secret_missing(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free", plan_status="active", stripe_customer_id=None)
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret=None,
        ),
    )

    with pytest.raises(HTTPException) as exc:
        enterprise.create_checkout(
            ws_id,
            enterprise.PlanCheckoutBody(plan="pro"),
            db,  # type: ignore[arg-type]
            principal,
            ws,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 501


def test_checkout_rejects_disallowed_redirect_origin(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free", plan_status="active", stripe_customer_id=None)
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret="whsec_123",
            cors_origins="https://app.example.com",
        ),
    )

    with pytest.raises(HTTPException) as exc:
        enterprise.create_checkout(
            ws_id,
            enterprise.PlanCheckoutBody(
                plan="pro",
                success_url="https://evil.example.net/phish",
            ),
            db,  # type: ignore[arg-type]
            principal,
            ws,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 400


def test_checkout_creates_stripe_session_with_price_data(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free", plan_status="active", stripe_customer_id=None)
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=False, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret="whsec_123",
            frontend_url="https://app.example.com",
        ),
    )

    captured: dict = {}

    def fake_post(url, *, data, headers, timeout):
        captured["url"] = url
        captured["data"] = data
        captured["headers"] = headers
        return httpx.Response(
            200,
            json={"id": "cs_test_abc", "url": "https://checkout.stripe.com/c/pay/cs_test_abc"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(enterprise.httpx, "post", fake_post)

    res = enterprise.create_checkout(
        ws_id,
        enterprise.PlanCheckoutBody(
            plan="pro",
            success_url="https://app.example.com/settings?billing=success",
            cancel_url="https://app.example.com/settings?billing=cancel",
        ),
        db,  # type: ignore[arg-type]
        principal,
        ws,  # type: ignore[arg-type]
    )
    assert res == {
        "mode": "stripe",
        "session_id": "cs_test_abc",
        "checkout_url": "https://checkout.stripe.com/c/pay/cs_test_abc",
    }
    assert captured["url"] == "https://api.stripe.com/v1/checkout/sessions"
    assert captured["headers"]["Authorization"] == "Bearer sk_test_123"
    assert captured["data"]["metadata[workspace_id]"] == str(ws_id)
    assert captured["data"]["metadata[plan]"] == "pro"
    assert captured["data"]["line_items[0][price_data][unit_amount]"] == "2900"
    assert captured["data"]["customer_email"] == "owner@example.com"
    assert db.commits == 1


def test_checkout_enterprise_requires_configured_price_id(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free", plan_status="active", stripe_customer_id=None)
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret="whsec_123",
        ),
    )

    with pytest.raises(HTTPException) as exc:
        enterprise.create_checkout(
            ws_id,
            enterprise.PlanCheckoutBody(plan="enterprise"),
            db,  # type: ignore[arg-type]
            principal,
            ws,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 400


def test_stripe_webhook_verifies_signature_and_updates_workspace(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        plan="free",
        plan_status="active",
        stripe_customer_id=None,
        stripe_subscription_id=None,
    )
    db = _FakeDb(ws)
    secret = "whsec_test_secret_123"
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(app_env="production", stripe_webhook_secret=secret),
    )

    app = FastAPI()
    app.include_router(enterprise.router)
    app.dependency_overrides[get_db] = lambda: db

    completed_payload = json.dumps(
        {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_1",
                    "client_reference_id": str(ws_id),
                    "customer": "cus_123",
                    "subscription": "sub_123",
                    "metadata": {"workspace_id": str(ws_id), "plan": "business"},
                }
            },
        }
    ).encode("utf-8")

    with TestClient(app) as client:
        # Bad signature rejected
        bad = client.post(
            "/api/v1/billing/webhook",
            content=completed_payload,
            headers={"Stripe-Signature": f"t={int(time.time())},v1=deadbeef"},
        )
        assert bad.status_code == 400
        assert ws.plan == "free"

        # Stale timestamp rejected
        stale = client.post(
            "/api/v1/billing/webhook",
            content=completed_payload,
            headers={"Stripe-Signature": _make_stripe_sig(completed_payload, secret, ts=100)},
        )
        assert stale.status_code == 400

        # Valid checkout.session.completed updates plan + Stripe IDs
        ok = client.post(
            "/api/v1/billing/webhook",
            content=completed_payload,
            headers={"Stripe-Signature": _make_stripe_sig(completed_payload, secret)},
        )
        assert ok.status_code == 200
        assert ok.json() == {"received": True}
        assert ws.plan == "business"
        assert ws.plan_status == "active"
        assert ws.stripe_customer_id == "cus_123"
        assert ws.stripe_subscription_id == "sub_123"

        # Valid subscription.deleted downgrades back to free
        deleted_payload = json.dumps(
            {
                "type": "customer.subscription.deleted",
                "data": {"object": {"id": "sub_123", "status": "canceled"}},
            }
        ).encode("utf-8")
        deleted = client.post(
            "/api/v1/billing/webhook",
            content=deleted_payload,
            headers={"Stripe-Signature": _make_stripe_sig(deleted_payload, secret)},
        )
        assert deleted.status_code == 200
        assert ws.plan == "free"
        assert ws.plan_status == "canceled"
        assert ws.stripe_subscription_id is None


def test_stripe_webhook_fails_closed_when_secret_unset(monkeypatch) -> None:
    db = _FakeDb(None)
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(app_env="production", stripe_webhook_secret=None),
    )

    app = FastAPI()
    app.include_router(enterprise.router)
    app.dependency_overrides[get_db] = lambda: db

    with TestClient(app) as client:
        resp = client.post("/api/v1/billing/webhook", content=b"{}")
    assert resp.status_code == 501


def test_unpaid_plan_status_strips_paid_entitlements() -> None:
    from app.services.plans import PLANS, get_plan

    ws = SimpleNamespace(plan="business", plan_status="unpaid")
    assert get_plan(ws) == PLANS["free"]  # type: ignore[arg-type]

    ws_active = SimpleNamespace(plan="business", plan_status="active")
    assert get_plan(ws_active) == PLANS["business"]  # type: ignore[arg-type]


def test_checkout_routes_existing_subscriber_to_billing_portal(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        plan="pro",
        plan_status="active",
        stripe_customer_id="cus_existing",
        stripe_subscription_id="sub_existing",
    )
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret="whsec_123",
            frontend_url="https://app.example.com",
        ),
    )

    def fake_post(url, *, data, headers, timeout):
        assert url == "https://api.stripe.com/v1/billing_portal/sessions"
        assert data["customer"] == "cus_existing"
        return httpx.Response(
            200,
            json={"id": "bps_123", "url": "https://billing.stripe.com/session/bps_123"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(enterprise.httpx, "post", fake_post)
    res = enterprise.create_checkout(
        ws_id,
        enterprise.PlanCheckoutBody(
            plan="business",
            success_url="https://app.example.com/settings?billing=success",
            cancel_url="https://app.example.com/settings?billing=cancel",
        ),
        db,  # type: ignore[arg-type]
        principal,
        ws,  # type: ignore[arg-type]
    )
    assert res == {
        "mode": "portal",
        "session_id": "bps_123",
        "checkout_url": "https://billing.stripe.com/session/bps_123",
    }
    assert ws.stripe_subscription_id == "sub_existing"


def test_stripe_webhook_ignores_stale_deletion_and_canceled_checkout(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        plan="business",
        plan_status="active",
        stripe_customer_id="cus_1",
        stripe_subscription_id="sub_new",
    )
    db = _FakeDb(ws)
    secret = "whsec_test_secret_123"
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret=secret,
        ),
    )
    monkeypatch.setattr(
        enterprise.httpx,
        "get",
        lambda url, *, headers, timeout: httpx.Response(
            200,
            json={"id": "sub_old", "status": "canceled"},
            request=httpx.Request("GET", url),
        ),
    )

    app = FastAPI()
    app.include_router(enterprise.router)
    app.dependency_overrides[get_db] = lambda: db

    with TestClient(app) as client:
        # Deletion for an older subscription must not downgrade sub_new.
        old_del = json.dumps(
            {
                "type": "customer.subscription.deleted",
                "data": {
                    "object": {
                        "id": "sub_old",
                        "metadata": {"workspace_id": str(ws_id)},
                    }
                },
            }
        ).encode("utf-8")
        r1 = client.post(
            "/api/v1/billing/webhook",
            content=old_del,
            headers={"Stripe-Signature": _make_stripe_sig(old_del, secret)},
        )
        assert r1.status_code == 200
        assert ws.plan == "business"
        assert ws.stripe_subscription_id == "sub_new"

        # Now cancel the active subscription.
        cur_del = json.dumps(
            {
                "type": "customer.subscription.deleted",
                "data": {"object": {"id": "sub_new", "status": "canceled"}},
            }
        ).encode("utf-8")
        r2 = client.post(
            "/api/v1/billing/webhook",
            content=cur_del,
            headers={"Stripe-Signature": _make_stripe_sig(cur_del, secret)},
        )
        assert r2.status_code == 200
        assert ws.plan == "free"
        assert ws.plan_status == "canceled"
        assert ws.stripe_subscription_id is None

        # Delayed checkout.session.completed for an old canceled subscription must not reactivate.
        stale_completed = json.dumps(
            {
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_old",
                        "client_reference_id": str(ws_id),
                        "customer": "cus_1",
                        "subscription": "sub_old",
                        "metadata": {"workspace_id": str(ws_id), "plan": "business"},
                    }
                },
            }
        ).encode("utf-8")
        r3 = client.post(
            "/api/v1/billing/webhook",
            content=stale_completed,
            headers={"Stripe-Signature": _make_stripe_sig(stale_completed, secret)},
        )
        assert r3.status_code == 200
        assert ws.plan == "free"
        assert ws.plan_status == "canceled"
        assert ws.stripe_subscription_id is None


def test_monitor_schemas_include_timeout_and_allow_plan_intervals() -> None:
    from app.schemas import MonitorCreate, MonitorOut, MonitorUpdate

    c = MonitorCreate(name="Fast", url="https://example.com", schedule_interval_minutes=5)
    assert c.schedule_interval_minutes == 5
    u = MonitorUpdate(schedule_interval_minutes=5)
    assert u.schedule_interval_minutes == 5
    assert "timeout_seconds" in MonitorOut.model_fields


def test_checkout_routes_unpaid_existing_subscription_to_portal(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        plan="business",
        plan_status="unpaid",
        stripe_customer_id="cus_unpaid",
        stripe_subscription_id="sub_unpaid",
    )
    db = _FakeDb(ws)
    principal = AuthPrincipal(user=None, is_internal=True, email="owner@example.com")
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret="whsec_123",
            frontend_url="https://app.example.com",
        ),
    )

    def fake_post(url, *, data, headers, timeout):
        assert url == "https://api.stripe.com/v1/billing_portal/sessions"
        assert data["customer"] == "cus_unpaid"
        return httpx.Response(
            200,
            json={"id": "bps_unpaid", "url": "https://billing.stripe.com/session/bps_unpaid"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(enterprise.httpx, "post", fake_post)
    res = enterprise.create_checkout(
        ws_id,
        enterprise.PlanCheckoutBody(
            plan="business",
            success_url="https://app.example.com/settings?billing=success",
            cancel_url="https://app.example.com/settings?billing=cancel",
        ),
        db,  # type: ignore[arg-type]
        principal,
        ws,  # type: ignore[arg-type]
    )
    assert res["mode"] == "portal"
    assert ws.stripe_subscription_id == "sub_unpaid"


def test_stripe_webhook_unpaid_downgrades_quotas_and_preserves_trialing(monkeypatch) -> None:
    from app.services.plans import PLANS, get_plan
    from app.services.usage import ai_token_limit, notification_limit

    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        plan="business",
        plan_status="active",
        stripe_customer_id="cus_u1",
        stripe_subscription_id="sub_u1",
    )
    db = _FakeDb(ws)
    secret = "whsec_test_secret_123"
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret=secret,
        ),
    )
    monkeypatch.setattr(
        enterprise.httpx,
        "get",
        lambda url, *, headers, timeout: httpx.Response(
            200,
            json={"id": "sub_trial", "status": "trialing"},
            request=httpx.Request("GET", url),
        ),
    )

    app = FastAPI()
    app.include_router(enterprise.router)
    app.dependency_overrides[get_db] = lambda: db

    with TestClient(app) as client:
        unpaid_evt = json.dumps(
            {
                "type": "customer.subscription.updated",
                "data": {
                    "object": {
                        "id": "sub_u1",
                        "status": "unpaid",
                        "metadata": {"workspace_id": str(ws_id), "plan": "business"},
                    }
                },
            }
        ).encode("utf-8")
        r_unpaid = client.post(
            "/api/v1/billing/webhook",
            content=unpaid_evt,
            headers={"Stripe-Signature": _make_stripe_sig(unpaid_evt, secret)},
        )
        assert r_unpaid.status_code == 200
        assert ws.plan_status == "unpaid"
        assert get_plan(ws) == PLANS["free"]  # type: ignore[arg-type]
        assert notification_limit(ws) == PLANS["free"].max_notifications_per_day  # type: ignore[arg-type]
        assert ai_token_limit(ws) == PLANS["free"].ai_tokens_per_day  # type: ignore[arg-type]

        # Fresh workspace completing checkout with a trialing subscription preserves "trialing".
        ws.stripe_subscription_id = None
        ws.plan = "free"
        ws.plan_status = "canceled"
        trial_evt = json.dumps(
            {
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_trial",
                        "client_reference_id": str(ws_id),
                        "customer": "cus_u1",
                        "subscription": "sub_trial",
                        "metadata": {"workspace_id": str(ws_id), "plan": "pro"},
                    }
                },
            }
        ).encode("utf-8")
        r_trial = client.post(
            "/api/v1/billing/webhook",
            content=trial_evt,
            headers={"Stripe-Signature": _make_stripe_sig(trial_evt, secret)},
        )
        assert r_trial.status_code == 200
        assert ws.plan == "pro"
        assert ws.plan_status == "trialing"
        assert ws.stripe_subscription_id == "sub_trial"

        # When stripe_secret is unset, an async unpaid checkout must not activate paid quotas.
        monkeypatch.setattr(
            enterprise,
            "get_settings",
            lambda: Settings(
                app_env="production", stripe_secret_key=None, stripe_webhook_secret=secret
            ),
        )
        ws.stripe_subscription_id = None
        ws.plan = "free"
        ws.plan_status = "active"
        async_unpaid = json.dumps(
            {
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_async",
                        "client_reference_id": str(ws_id),
                        "customer": "cus_u1",
                        "subscription": "sub_async",
                        "payment_status": "unpaid",
                        "metadata": {"workspace_id": str(ws_id), "plan": "business"},
                    }
                },
            }
        ).encode("utf-8")
        r_async = client.post(
            "/api/v1/billing/webhook",
            content=async_unpaid,
            headers={"Stripe-Signature": _make_stripe_sig(async_unpaid, secret)},
        )
        assert r_async.status_code == 200
        assert ws.plan == "free"
        assert ws.stripe_subscription_id is None


def test_stripe_webhook_shares_deleted_subscription_across_workers(monkeypatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import Workspace

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    secret = "whsec_test_secret_123"
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="production",
            stripe_secret_key=None,
            stripe_webhook_secret=secret,
        ),
    )

    try:
        with factory() as db:
            ws = Workspace(
                name="Shared Stripe WS",
                plan="business",
                plan_status="active",
                stripe_customer_id="cus_shared",
                stripe_subscription_id="sub_shared_1",
            )
            db.add(ws)
            db.commit()
            ws_id = ws.id

        app = FastAPI()
        app.include_router(enterprise.router)

        def _override_db():
            with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db

        with TestClient(app) as client:
            del_evt = json.dumps(
                {
                    "type": "customer.subscription.deleted",
                    "data": {
                        "object": {
                            "id": "sub_shared_1",
                            "status": "canceled",
                            "metadata": {"workspace_id": str(ws_id)},
                        }
                    },
                }
            ).encode("utf-8")
            r_del = client.post(
                "/api/v1/billing/webhook",
                content=del_evt,
                headers={"Stripe-Signature": _make_stripe_sig(del_evt, secret)},
            )
            assert r_del.status_code == 200

            # Simulate a second worker process whose in-memory deque does not have sub_shared_1.
            enterprise._DELETED_SUBSCRIPTION_IDS.clear()

            delayed_checkout = json.dumps(
                {
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_delayed_shared",
                            "client_reference_id": str(ws_id),
                            "customer": "cus_shared",
                            "subscription": "sub_shared_1",
                            "payment_status": "paid",
                            "metadata": {"workspace_id": str(ws_id), "plan": "business"},
                        }
                    },
                }
            ).encode("utf-8")
            r_chk = client.post(
                "/api/v1/billing/webhook",
                content=delayed_checkout,
                headers={"Stripe-Signature": _make_stripe_sig(delayed_checkout, secret)},
            )
            assert r_chk.status_code == 200

        with factory() as db:
            refreshed = db.get(Workspace, ws_id)
            assert refreshed is not None
            assert refreshed.plan == "free"
            assert refreshed.plan_status == "canceled"
            assert refreshed.stripe_subscription_id is None
    finally:
        engine.dispose()


def test_plans_exist() -> None:
    assert "free" in PLANS and "pro" in PLANS
    ws = Workspace(name="x", plan="pro")
    assert get_plan(ws).max_monitors >= PLANS["free"].max_monitors
