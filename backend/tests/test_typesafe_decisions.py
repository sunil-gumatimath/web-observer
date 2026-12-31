"""Unit tests for the TypeSafe AI (System One / Jev) client and two-stage gatekeeper."""

from __future__ import annotations

import uuid

import httpx
import pytest

from app.config import Settings
from app.services import ai_summary, typesafe_decisions
from app.services.ai_summary import enrich_change
from app.services.typesafe_decisions import (
    TypeSafeDecision,
    build_systemone_payload,
    evaluate_typesafe_decision,
    parse_typesafe_response,
)


def test_build_systemone_payload_basic() -> None:
    payload = build_systemone_payload(
        monitor_name="Stripe Pricing",
        url="https://stripe.com/pricing",
        mode="page_content",
        deterministic_summary="Line changed",
        diff_text="+ Pro plan: $29\n- Pro plan: $20",
    )
    assert payload["model"] == "jev-latest"
    assert payload["state"]["monitor"] == {
        "name": "Stripe Pricing",
        "url": "https://stripe.com/pricing",
        "mode": "page_content",
    }
    assert payload["state"]["diff"] == "+ Pro plan: $29\n- Pro plan: $20"
    assert "watch_note" not in payload["state"]
    assert "semantic_trigger" not in payload["state"]
    assert "is_noise" in payload["questions"]
    assert "has_category" in payload["questions"]
    assert "category" in payload["questions"]
    assert "other" not in payload["questions"]["category"]["criteria"]
    assert "impact" in payload["questions"]
    assert "matches_watch" not in payload["questions"]
    assert "matches_semantic" not in payload["questions"]


def test_build_systemone_payload_with_watch_and_trigger() -> None:
    payload = build_systemone_payload(
        monitor_name="Stripe Pricing",
        url="https://stripe.com/pricing",
        mode="page_content",
        deterministic_summary="Line changed",
        diff_text="+ Pro plan: $29\n- Pro plan: $20",
        watch_note="only alert on price changes",
        semantic_trigger="price increase > $5",
    )
    assert payload["state"]["watch_note"] == "only alert on price changes"
    # Raw text preserved cleanly in structured JSON state (no HTML entity mangling).
    assert payload["state"]["semantic_trigger"] == "price increase > $5"
    assert "matches_watch" in payload["questions"]
    assert "matches_semantic" in payload["questions"]


def test_parse_typesafe_response_signal() -> None:
    raw = {
        "model": "jev-latest",
        "answers": {
            "is_noise": {"type": "noul", "noul": 0.05},
            "has_category": {"type": "noul", "noul": 0.96},
            "category": {"type": "choice", "choice": "pricing"},
            "impact": {"type": "choice", "choice": "high"},
        },
        "usage": {"input_tokens": 120, "output_tokens": 0},
    }
    decision = parse_typesafe_response(raw, noise_threshold=0.70)
    assert decision.is_noise is False
    assert decision.category == "pricing"
    assert decision.impact == "high"
    assert decision.confidence == 0.95
    assert decision.tokens_used == 120
    assert decision.noise_reason is None


def test_parse_typesafe_response_companion_noul_maps_to_other() -> None:
    raw = {
        "model": "jev-latest",
        "answers": {
            "is_noise": {"type": "noul", "noul": 0.2},
            "has_category": {"type": "noul", "noul": 0.15},
            "category": {"type": "choice", "choice": "content"},
            "impact": {"type": "choice", "choice": "low"},
        },
    }
    decision = parse_typesafe_response(raw, noise_threshold=0.70)
    assert decision.category == "other"


def test_parse_typesafe_response_noise_high_prob() -> None:
    raw = {
        "model": "jev-latest",
        "answers": {
            "is_noise": {"type": "noul", "noul": 0.92},
            "has_category": {"type": "noul", "noul": 0.8},
            "category": {"type": "choice", "choice": "content"},
            "impact": {"type": "choice", "choice": "low"},
        },
        "usage": {"input_tokens": 80, "output_tokens": 0},
    }
    decision = parse_typesafe_response(raw, noise_threshold=0.70)
    assert decision.is_noise is True
    assert decision.category == "content"
    assert decision.impact == "low"
    assert decision.confidence == 0.92
    assert "routine noise/boilerplate" in (decision.noise_reason or "")


def test_parse_typesafe_response_watch_not_matched_uses_match_confidence() -> None:
    raw = {
        "model": "jev-latest",
        "answers": {
            # Real change (low noise_prob) that does NOT match watch criteria.
            "is_noise": {"type": "noul", "noul": 0.05},
            "matches_watch": {"type": "noul", "noul": 0.12},
            "has_category": {"type": "noul", "noul": 0.9},
            "category": {"type": "choice", "choice": "content"},
            "impact": {"type": "choice", "choice": "low"},
        },
    }
    decision = parse_typesafe_response(raw, noise_threshold=0.70, has_watch=True)
    assert decision.is_noise is True
    assert "does not match watch criteria" in (decision.noise_reason or "")
    assert "0.12" in (decision.noise_reason or "")
    # Confidence reflects 1 - best_match (0.88), not noise_prob (0.05).
    assert decision.confidence == 0.88


def test_parse_typesafe_response_both_criteria_logs_highest_match() -> None:
    raw = {
        "answers": {
            "is_noise": {"noul": 0.1},
            "matches_watch": {"noul": 0.28},
            "matches_semantic": {"noul": 0.04},
        }
    }
    decision = parse_typesafe_response(raw, noise_threshold=0.70, has_watch=True, has_semantic=True)
    assert decision.is_noise is True
    assert "highest match probability 0.28" in (decision.noise_reason or "")
    assert decision.confidence == 0.72


def test_parse_typesafe_response_confirmed_match_overrides_missing_semantic_and_noise() -> None:
    raw = {
        "answers": {
            "is_noise": {"noul": 0.95},
            "matches_watch": {"noul": 0.85},
            # matches_semantic missing / null
        }
    }
    decision = parse_typesafe_response(raw, noise_threshold=0.70, has_watch=True, has_semantic=True)
    assert decision.is_noise is False
    assert decision.noise_reason is None
    assert decision.confidence == 0.85


def test_evaluate_typesafe_decision_no_key_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = Settings(app_env="development", typesafe_api_key=None)
    monkeypatch.setattr(typesafe_decisions, "get_settings", lambda: s)
    out = evaluate_typesafe_decision(
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="text",
        diff_text="diff",
        api_key=None,
    )
    assert out is None


def test_evaluate_typesafe_decision_mock_post_and_retry_529(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeResponse:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}
            self.headers: dict[str, str] = {}
            self.content = b""

        def json(self) -> dict:
            return self._body

    def fake_post(url: str, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return FakeResponse(529)
        return FakeResponse(
            200,
            {
                "model": "jev-latest",
                "answers": {
                    "is_noise": {"type": "noul", "noul": 0.04},
                    "has_category": {"type": "noul", "noul": 0.99},
                    "category": {"type": "choice", "choice": "security"},
                    "impact": {"type": "choice", "choice": "critical"},
                },
                "usage": {"input_tokens": 95, "output_tokens": 0},
            },
        )

    monkeypatch.setattr(typesafe_decisions, "_pinned_post", fake_post)
    monkeypatch.setattr(typesafe_decisions.time, "sleep", lambda _: None)

    decision = evaluate_typesafe_decision(
        monitor_name="CVE Monitor",
        url="https://example.com/security",
        mode="page_content",
        deterministic_summary="Security update",
        diff_text="+ CVE-2026-1234: RCE in parser",
        api_key="test-typesafe-key",
    )
    assert len(calls) == 2
    assert calls[0] == "https://api.typesafe.ai/v1/systemone"
    assert decision is not None
    assert decision.is_noise is False
    assert decision.category == "security"
    assert decision.impact == "critical"
    assert decision.confidence == 0.96


def test_evaluate_typesafe_decision_transport_error_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args, **kwargs):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(typesafe_decisions, "_pinned_post", boom)
    monkeypatch.setattr(typesafe_decisions.time, "sleep", lambda _: None)

    assert (
        evaluate_typesafe_decision(
            monitor_name="Docs",
            url="https://example.com",
            mode="page_content",
            deterministic_summary="x",
            diff_text="y",
            api_key="test-typesafe-key",
        )
        is None
    )


def test_enrich_change_typesafe_gate_filters_noise(monkeypatch: pytest.MonkeyPatch) -> None:
    """When TypeSafe determines noise, Stage 2 (LLM call) must never be invoked."""
    s = Settings()
    s.typesafe_enabled = True
    s.typesafe_api_key = "test-typesafe-key"
    s.llm_api_key = "test-llm-key"
    monkeypatch.setattr(ai_summary, "get_settings", lambda: s)

    fake_decision = TypeSafeDecision(
        is_noise=True,
        noise_probability=0.95,
        noise_reason="TypeSafe triage: routine noise/boilerplate",
        category="design",
        impact="low",
        confidence=0.95,
        tokens_used=50,
        model="jev-latest",
    )
    monkeypatch.setattr(typesafe_decisions, "evaluate_typesafe_decision", lambda **_: fake_decision)

    llm_called = False

    def fake_llm(*args, **kwargs):
        nonlocal llm_called
        llm_called = True
        return ("summary", "content", False, None, 10, None, None, None, "m")

    monkeypatch.setattr(ai_summary, "_call_llm_combined", fake_llm)

    enrichment = enrich_change(
        workspace_id="00000000-0000-0000-0000-000000000001",
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="Layout shift",
        diff_text='+ style="margin-top: 10px;"',
        watch_note="only pricing changes",
    )
    assert enrichment.is_noise is True
    assert enrichment.provider == "typesafe"
    assert enrichment.category == "design"
    assert enrichment.impact == "low"
    assert "[AI triage]" in enrichment.summary
    assert llm_called is False


def test_enrich_change_typesafe_signal_with_llm_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """When TypeSafe passes a change, Stage 2 generates the narrative summary."""
    s = Settings()
    s.typesafe_enabled = True
    s.typesafe_api_key = "test-typesafe-key"
    s.llm_api_key = "test-llm-key"
    monkeypatch.setattr(ai_summary, "get_settings", lambda: s)
    monkeypatch.setattr(ai_summary, "_dedup_get", lambda _: None)

    fake_decision = TypeSafeDecision(
        is_noise=False,
        noise_probability=0.05,
        noise_reason=None,
        category="pricing",
        impact="high",
        confidence=0.95,
        tokens_used=60,
        model="jev-latest",
    )
    monkeypatch.setattr(typesafe_decisions, "evaluate_typesafe_decision", lambda **_: fake_decision)

    def fake_llm(*args, **kwargs):
        return (
            "Pro plan increased from $20 to $29 per month.",
            "pricing",
            False,
            None,
            45,
            "Price increase on Pro tier",
            "high",
            0.92,
            "deepseek/deepseek-v4.1-flash:free",
        )

    monkeypatch.setattr(ai_summary, "_call_llm_combined", fake_llm)

    enrichment = enrich_change(
        workspace_id=uuid.uuid4(),
        monitor_name="Pricing",
        url="https://example.com/pricing",
        mode="page_content",
        deterministic_summary="Price change",
        diff_text="+ $29\n- $20",
        watch_note="only pricing changes",
    )
    assert enrichment.is_noise is False
    assert enrichment.provider == "llm"
    assert enrichment.category == "pricing"
    assert enrichment.impact == "high"
    assert enrichment.confidence == 0.92
    assert enrichment.title == "Price increase on Pro tier"
    assert "Pro plan increased from $20 to $29" in enrichment.summary
    assert enrichment.tokens_used == 105  # TypeSafe (60) + LLM (45)
