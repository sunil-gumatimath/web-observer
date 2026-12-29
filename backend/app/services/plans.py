"""Workspace plans and limit enforcement."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Monitor, Workspace, WorkspaceMember
from app.services.usage import QuotaExceeded, get_or_create_counter


@dataclass(frozen=True)
class PlanLimits:
    name: str
    max_monitors: int
    max_checks_per_day: int
    max_browser_checks_per_day: int
    min_interval_minutes: int
    ai_summaries: bool
    ai_tokens_per_day: int
    webhooks: bool
    api_keys: bool
    seats: int
    price_monthly_usd: int
    # Defaulted so PlanLimits values constructed by other modules/tests that
    # predate this limit keep working.
    max_notifications_per_day: int = 200


# Solo / personal use: "free" is intentionally generous (billing skipped for now).
PLANS: dict[str, PlanLimits] = {
    "free": PlanLimits(
        name="free",
        max_monitors=100,
        max_checks_per_day=5000,
        max_browser_checks_per_day=200,
        max_notifications_per_day=200,
        min_interval_minutes=15,
        ai_summaries=True,
        ai_tokens_per_day=100_000,
        webhooks=True,
        api_keys=True,
        seats=5,
        price_monthly_usd=0,
    ),
    "pro": PlanLimits(
        name="pro",
        max_monitors=100,
        max_checks_per_day=5000,
        max_browser_checks_per_day=200,
        max_notifications_per_day=1_000,
        min_interval_minutes=15,
        ai_summaries=True,
        ai_tokens_per_day=500_000,
        webhooks=True,
        api_keys=True,
        seats=10,
        price_monthly_usd=29,
    ),
    "business": PlanLimits(
        name="business",
        max_monitors=500,
        max_checks_per_day=25000,
        max_browser_checks_per_day=1000,
        max_notifications_per_day=5_000,
        min_interval_minutes=5,
        ai_summaries=True,
        ai_tokens_per_day=2_000_000,
        webhooks=True,
        api_keys=True,
        seats=50,
        price_monthly_usd=99,
    ),
    "enterprise": PlanLimits(
        name="enterprise",
        max_monitors=5000,
        max_checks_per_day=200000,
        max_browser_checks_per_day=10000,
        max_notifications_per_day=20_000,
        min_interval_minutes=5,
        ai_summaries=True,
        ai_tokens_per_day=10_000_000,
        webhooks=True,
        api_keys=True,
        seats=1000,
        price_monthly_usd=0,  # custom
    ),
}


ACTIVE_PAID_PLAN_STATUSES: frozenset[str] = frozenset({"active", "trialing", "past_due"})


def get_plan(workspace: Workspace) -> PlanLimits:
    plan_name = workspace.plan or "free"
    if plan_name != "free":
        status = (getattr(workspace, "plan_status", None) or "").strip().lower()
        if status not in ACTIVE_PAID_PLAN_STATUSES:
            return PLANS["free"]
    return PLANS.get(plan_name, PLANS["free"])


def assert_can_create_monitor(db: Session, workspace: Workspace) -> None:
    # Lock the workspace row so concurrent creates serialize the count check.
    ws_id = getattr(workspace, "id", None)
    if ws_id is not None and isinstance(db, Session):
        db.scalar(select(Workspace.id).where(Workspace.id == ws_id).with_for_update())
    limits = get_plan(workspace)
    count = db.scalar(
        select(func.count()).select_from(Monitor).where(Monitor.workspace_id == workspace.id)
    )
    if count is not None and count >= limits.max_monitors:
        raise QuotaExceeded(f"Plan {limits.name} allows {limits.max_monitors} monitors")


def assert_can_add_member(db: Session, workspace: Workspace) -> None:
    # Lock the workspace row so concurrent seat additions serialize the count check.
    ws_id = getattr(workspace, "id", None)
    if ws_id is not None and isinstance(db, Session):
        db.scalar(select(Workspace.id).where(Workspace.id == ws_id).with_for_update())
    limits = get_plan(workspace)
    count = db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .where(WorkspaceMember.workspace_id == workspace.id)
    )
    if count is not None and count >= limits.seats:
        raise QuotaExceeded(f"Plan {limits.name} allows {limits.seats} seats")


def assert_can_run_check_for_workspace(db: Session, workspace: Workspace) -> None:
    limits = get_plan(workspace)
    counter = get_or_create_counter(db, workspace.id)
    if counter.checks_count >= limits.max_checks_per_day:
        raise QuotaExceeded(
            f"Plan {limits.name} daily check quota exceeded ({limits.max_checks_per_day}/day)"
        )


def plans_public() -> list[dict]:
    return [
        {
            "id": p.name,
            "max_monitors": p.max_monitors,
            "max_checks_per_day": p.max_checks_per_day,
            "max_browser_checks_per_day": p.max_browser_checks_per_day,
            "max_notifications_per_day": p.max_notifications_per_day,
            "min_interval_minutes": p.min_interval_minutes,
            "ai_summaries": p.ai_summaries,
            "ai_tokens_per_day": p.ai_tokens_per_day,
            "webhooks": p.webhooks,
            "api_keys": p.api_keys,
            "seats": p.seats,
            "price_monthly_usd": p.price_monthly_usd,
        }
        for p in PLANS.values()
    ]
