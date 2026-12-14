"""Tests for Turnstile/Stripe cleanup and config dead code (#124, #127)."""

from __future__ import annotations

from pathlib import Path

from app.config import Settings
from app.models.entities import Workspace
from app.routers import enterprise
from app.services.plans import PLANS, get_plan


def test_settings_removed_unused_clerk_and_stripe_fields() -> None:
    for removed in (
        "clerk_secret_key",
        "stripe_secret_key",
        "stripe_webhook_secret",
        "stripe_price_pro",
        "stripe_price_business",
        "stripe_price_enterprise",
    ):
        assert removed not in Settings.model_fields
    s = Settings()
    assert not hasattr(s, "clerk_secret_key")
    assert not hasattr(s, "stripe_secret_key")


def test_env_example_has_no_inert_turnstile_clerk_secret_or_stripe_vars() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / ".env.example").read_text(encoding="utf-8")
    assert "TURNSTILE_SITEKEY" not in text
    assert "TURNSTILE_SECRET_KEY" not in text
    assert "CLERK_SECRET_KEY" not in text
    assert "STRIPE_" not in text


def test_stripe_routes_removed_and_plans_exist() -> None:
    paths = {route.path for route in enterprise.router.routes}  # type: ignore[attr-defined]
    assert "/api/v1/billing/plans" in paths
    assert "/api/v1/billing/webhook" not in paths
    assert "/api/v1/workspaces/{workspace_id}/billing/checkout" not in paths
    assert "free" in PLANS and "pro" in PLANS
    ws = Workspace(name="x", plan="pro")
    assert get_plan(ws).max_monitors >= PLANS["free"].max_monitors
