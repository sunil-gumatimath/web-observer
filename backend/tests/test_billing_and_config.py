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
from app.routers import enterprise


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
