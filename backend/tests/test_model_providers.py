"""Provider routing, catalog and failover tests.

Covers the behaviour that the model catalog introduced: a base URL selects the
provider (and therefore the default model), failover never leaves the
provider, only free models are published, and the catalog stays internally
consistent.
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.services import model_catalog
from app.services.ai_summary import _candidate_models, _effective_llm
from app.services.model_catalog import (
    PROVIDERS,
    SANDBASE_BASE,
    ModelEntry,
    Provider,
    all_candidates_for_base,
    candidates_for_base,
    output_cap_for,
    provider_for_base,
)

PRIMARY_FREE = "deepseek/deepseek-v4.1-flash:free"
FAILOVER_FREE = "deepseek/deepseek-v4.1-flash-1214:free"


def _settings(**overrides: object) -> Settings:
    s = Settings(
        llm_api_key="sb-key",
        llm_api_base=SANDBASE_BASE,
        llm_model=PRIMARY_FREE,
        llm_fallback_models="",
        _env_file=None,  # type: ignore[call-arg]
    )
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


def test_sandbase_base_uses_the_sandbase_key_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    monkeypatch.setattr("app.services.ai_summary.get_settings", lambda: settings)

    cfg = _effective_llm(None)

    assert cfg["api_base"] == SANDBASE_BASE
    assert cfg["api_key"] == "sb-key"
    assert cfg["model"] == PRIMARY_FREE


def test_failover_candidates_stay_on_the_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    monkeypatch.setattr("app.services.ai_summary.get_settings", lambda: settings)

    candidates = _candidate_models(PRIMARY_FREE, SANDBASE_BASE)

    assert candidates == [PRIMARY_FREE, FAILOVER_FREE]


def test_explicit_fallback_list_drops_other_providers_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        llm_fallback_models=f"gemini-3.5-flash-lite,{FAILOVER_FREE}",
    )
    monkeypatch.setattr("app.services.ai_summary.get_settings", lambda: settings)

    candidates = _candidate_models(PRIMARY_FREE, SANDBASE_BASE)

    assert FAILOVER_FREE in candidates
    assert "gemini-3.5-flash-lite" not in candidates


def test_fallback_none_disables_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(llm_fallback_models="none")
    monkeypatch.setattr("app.services.ai_summary.get_settings", lambda: settings)

    assert _candidate_models(PRIMARY_FREE, SANDBASE_BASE) == [PRIMARY_FREE]


def test_unknown_base_gets_no_catalog_failovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(llm_api_base="https://api.openai.com/v1")
    monkeypatch.setattr("app.services.ai_summary.get_settings", lambda: settings)

    candidates = _candidate_models("gpt-4o-mini", "https://api.openai.com/v1")

    assert candidates == ["gpt-4o-mini"]


def test_catalog_models_are_unique_free_and_scoped_to_their_provider() -> None:
    seen: set[str] = set()
    for provider in PROVIDERS:
        assert provider.free is True, f"non-free provider in catalog: {provider.id}"
        for model in provider.models:
            assert model.value not in seen, f"duplicate model id: {model.value}"
            seen.add(model.value)
            assert model.base == provider.base
            assert model.value.endswith(":free"), f"non-free model in catalog: {model.value}"


def test_catalog_base_lookup_is_normalised() -> None:
    assert provider_for_base(f"{SANDBASE_BASE}/") is not None
    assert provider_for_base(SANDBASE_BASE).id == "sandbase"  # type: ignore[union-attr]
    assert provider_for_base("https://api.openai.com/v1") is None


def test_candidates_for_base_returns_only_that_providers_models() -> None:
    models = candidates_for_base(SANDBASE_BASE)

    assert models == [PRIMARY_FREE, FAILOVER_FREE]
    assert all("gemini" not in model for model in models)
    assert candidates_for_base("https://api.openai.com/v1") == []


def test_verified_candidates_exclude_unverified_and_unsafe_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failover attempt spends quota, so the default chain is verified-only."""
    test_provider = Provider(
        id="sandbase",
        label="SandBase",
        base=SANDBASE_BASE,
        models=[
            ModelEntry(
                value=PRIMARY_FREE,
                label="Verified",
                provider="sandbase",
                base=SANDBASE_BASE,
                verified_at=400,
                failover_safe=True,
            ),
            ModelEntry(
                value="unverified/safe:free",
                label="Unverified",
                provider="sandbase",
                base=SANDBASE_BASE,
                verified_at=None,
                failover_safe=True,
            ),
            ModelEntry(
                value="unverified/unsafe:free",
                label="Unsafe",
                provider="sandbase",
                base=SANDBASE_BASE,
                verified_at=None,
                failover_safe=False,
            ),
        ],
    )
    monkeypatch.setattr(model_catalog, "PROVIDERS", [test_provider])

    verified = candidates_for_base(SANDBASE_BASE, verified_only=True)
    full = candidates_for_base(SANDBASE_BASE)

    assert verified == [PRIMARY_FREE]
    assert "unverified/safe:free" in full
    assert "unverified/unsafe:free" not in full
    assert "unverified/unsafe:free" in all_candidates_for_base(SANDBASE_BASE)


def test_catalog_exposes_at_least_one_usable_failover_model() -> None:
    for provider in PROVIDERS:
        assert any(model.usable and model.failover_safe for model in provider.models), (
            f"no usable failover-safe model for provider {provider.id}"
        )


def test_output_cap_only_expands_for_models_measured_to_need_it() -> None:
    """A per-model cap must never shrink the caller's budget."""
    assert output_cap_for(SANDBASE_BASE, PRIMARY_FREE, 200) == 400
    assert output_cap_for(SANDBASE_BASE, FAILOVER_FREE, 200) == 400
    # An explicit larger default wins over the catalog hint.
    assert output_cap_for(SANDBASE_BASE, PRIMARY_FREE, 1200) == 1200
    # Unknown model or unknown base: keep the caller's default.
    assert output_cap_for(SANDBASE_BASE, "not/a-real-model:free", 200) == 200
    assert output_cap_for("https://api.example.com/v1", PRIMARY_FREE, 200) == 200


def test_sandbase_provider_omits_paid_models() -> None:
    all_models = all_candidates_for_base(SANDBASE_BASE)
    assert all(m.endswith(":free") for m in all_models)
    assert "google/gemini-3.5-flash-lite" not in all_models
    assert "openai/gpt-4o-mini" not in all_models
