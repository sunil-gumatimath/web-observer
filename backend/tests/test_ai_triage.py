"""Tests for AI triage (noise suppression by watch note) and notification gating."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.models import ChangeEvent
from app.services import ai_summary
from app.services.ai_summary import TRIAGE_MARKER, apply_triage_reason, enrich_change
from app.services.pipeline import _queue_notifications


def _settings_with_key() -> Settings:
    s = Settings()
    s.ai_summaries_enabled = True
    s.llm_api_key = "test-key"
    s.typesafe_enabled = False
    s.typesafe_api_key = None
    s.ai_max_diff_chars = 6000
    return s


def test_triage_no_watch_note_is_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    """Monitors without a watch note are never marked as noise."""
    monkeypatch.setattr(ai_summary, "get_settings", _settings_with_key)
    monkeypatch.setattr(
        ai_summary,
        "_call_llm_combined",
        lambda **_k: ("Summary", "content", False, None, 10, "Title", "low", 0.8, "m"),
    )
    out = enrich_change(
        workspace_id="w1",
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="Changed",
        diff_text="+ changed something",
        watch_note=None,
    )
    assert out.is_noise is False
    assert out.noise_reason is None


def test_triage_no_llm_key_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an LLM key we must never suppress a real change."""
    s = Settings()
    s.ai_summaries_enabled = True
    s.llm_api_key = ""
    s.typesafe_enabled = False
    s.typesafe_api_key = None
    monkeypatch.setattr(ai_summary, "get_settings", lambda: s)
    out = enrich_change(
        workspace_id="w1",
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="Changed",
        diff_text="+ changed something",
        watch_note="only pricing changes",
    )
    assert out.is_noise is False
    assert out.noise_reason is None


def test_triage_noise_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_summary, "get_settings", _settings_with_key)
    monkeypatch.setattr(ai_summary, "_dedup_get", lambda _: None)
    monkeypatch.setattr(
        ai_summary,
        "_call_llm_combined",
        lambda **_k: (
            "Timestamp updated",
            "other",
            True,
            "Routine timestamp update irrelevant to pricing",
            12,
            None,
            None,
            None,
            "m",
        ),
    )

    out = enrich_change(
        workspace_id="w1",
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="Changed",
        diff_text="+ 2024-01-01T00:00:00Z",
        watch_note="only pricing changes",
    )
    assert out.is_noise is True
    assert out.noise_reason == "Routine timestamp update irrelevant to pricing"
    surfaced = apply_triage_reason(out, out.noise_reason or "", watch_note="only pricing changes")
    assert TRIAGE_MARKER in surfaced.summary


def test_triage_noise_no(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_summary, "get_settings", _settings_with_key)
    monkeypatch.setattr(ai_summary, "_dedup_get", lambda _: None)
    monkeypatch.setattr(
        ai_summary,
        "_call_llm_combined",
        lambda **_k: ("Price changed", "pricing", False, None, 12, None, None, None, "m"),
    )

    out = enrich_change(
        workspace_id="w1",
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="Changed",
        diff_text="+ price changed to $19",
        watch_note="only pricing changes",
    )
    assert out.is_noise is False
    assert out.noise_reason is None


def test_triage_llm_error_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_summary, "get_settings", _settings_with_key)
    monkeypatch.setattr(ai_summary, "_dedup_get", lambda _: None)

    def boom(**_: object):
        raise RuntimeError("llm down")

    monkeypatch.setattr(ai_summary, "_call_llm_combined", boom)

    out = enrich_change(
        workspace_id="w1",
        monitor_name="Docs",
        url="https://example.com",
        mode="page_content",
        deterministic_summary="Changed",
        diff_text="+ price changed to $19",
        watch_note="only pricing changes",
    )
    assert out.is_noise is False
    assert out.noise_reason is None


class _Ctx:
    enrichment = None  # type: ignore[assignment]


def test_queue_notifications_skips_noise() -> None:
    """Triaged-noise changes produce no outbox or webhook rows."""
    change = ChangeEvent(is_noise=True)
    monitor = object()  # not touched in the noise branch
    outbox_ids, webhook_ids = _queue_notifications(
        db=None,
        monitor=monitor,
        change=change,
        ctx=_Ctx(),  # type: ignore[arg-type]
    )
    assert outbox_ids == []
    assert webhook_ids == []


def test_workspace_key_resolution_uses_production_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real BYOK resolver instead of re-implementing it inline."""
    from types import SimpleNamespace

    from app.services import crypto

    monkeypatch.setattr(crypto, "decrypt_secret", lambda _: "custom-workspace-key")
    monkeypatch.setattr(ai_summary, "validate_provider_base", lambda base: base)
    workspace = SimpleNamespace(
        llm_api_key="encrypted-key",
        llm_api_base="https://workspace.example/v1",
        llm_model="custom-model",
    )
    cfg = ai_summary.workspace_llm_config(workspace)
    assert cfg is not None
    assert cfg["api_key"] == "custom-workspace-key"
    assert cfg["api_base"] == "https://workspace.example/v1"
    assert cfg["model"] == "custom-model"
