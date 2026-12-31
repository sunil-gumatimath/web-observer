"""Model catalog for the LLM providers this app supports.

Single source of truth for the model picker in the UI and for the server-side
defaults. Probe status is tracked per entry; a model is marked verified only
when it produces a complete response to the app's real summarisation prompt
(system prompt + ``<untrusted_*>`` fences + strict JSON output) within its
measured output-token budget.

Two things decide whether a model is usable here:

* the provider is free ($0 pricing) or the workspace
  supplies its own paid key, and
* the model is marked ``failover_safe`` for automatic failover. A model that
  answered the summary probe but failed Q&A/digest stays selectable by users
  while being skipped by the default failover chain.
* the model returns a *complete* JSON object inside the output budget. Most
  reasoning models spend the whole budget on hidden thinking tokens and return
  an empty or truncated body, which the app treats as a failure.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# SandBase AI: unified OpenAI-compatible multi-provider gateway.
SANDBASE_BASE = "https://api.sandbase.ai/v1"


@dataclass(frozen=True)
class ModelEntry:
    """One selectable model."""

    value: str
    label: str
    provider: str
    base: str
    #: Why the model is ranked where it is, and any caveat the user needs.
    note: str = ""
    recommended: bool = False
    #: Output-token budget the model was measured to need, or None when the
    #: model never produced a complete reply. 200 means it fits the app's
    #: default cap; higher values are applied only to this model so reasoning
    #: models get room without inflating every other request.
    verified_at: int | None = None
    #: A model may answer the summary prompt but fail other features (Q&A,
    #: digest). Such models stay selectable but are skipped by default failover.
    failover_safe: bool = True

    @property
    def verified_200(self) -> bool:
        """True when the model completes the task inside the default cap."""
        return self.verified_at == 200

    @property
    def usable(self) -> bool:
        """True when the model produced a complete reply at any measured cap."""
        return self.verified_at is not None


@dataclass(frozen=True)
class Provider:
    """A provider (base URL) and the models it offers."""

    id: str
    label: str
    base: str
    models: list[ModelEntry] = field(default_factory=list)
    #: True when every model on this provider is free to use.
    free: bool = True


# ---------------------------------------------------------------------------
# SandBase AI — free models only (`:free` tier).
#
# Probed against `https://api.sandbase.ai/v1/chat/completions` on 2026-12-31
# with this app's summary+triage JSON, change Q&A, and digest prompts. Paid
# models are intentionally omitted from the catalog so only free models are
# offered and used for failover. Both free DeepSeek variants carry small
# reasoning overhead (~24-46 tokens), so `verified_at=400` allocates a
# 400-token output cap automatically.
# ---------------------------------------------------------------------------
_SANDBASE_MODELS: list[ModelEntry] = [
    ModelEntry(
        value="deepseek/deepseek-v4.1-flash:free",
        label="DeepSeek V4.1 Flash (free) — SandBase",
        provider="sandbase",
        base=SANDBASE_BASE,
        note="Recommended free model on SandBase (400-token cap allocated for reasoning overhead). Passed summary and Q&A probes; may occasionally return 503 under load.",
        recommended=True,
        verified_at=400,
    ),
    ModelEntry(
        value="deepseek/deepseek-v4.1-flash-1214:free",
        label="DeepSeek V4.1 Flash 1214 (free) — SandBase",
        provider="sandbase",
        base=SANDBASE_BASE,
        note="Free failover on SandBase (400-token cap allocated for reasoning overhead). Passed summary probe; may occasionally return 503 under load.",
        verified_at=400,
    ),
]

PROVIDERS: list[Provider] = [
    Provider(
        id="sandbase",
        label="SandBase AI (free models)",
        base=SANDBASE_BASE,
        models=_SANDBASE_MODELS,
        free=True,
    ),
]

#: Base URL -> provider id, so a stored base can be matched to its catalog.
PROVIDER_BY_BASE: dict[str, str] = {p.base: p.id for p in PROVIDERS}


def all_candidates_for_base(base: str | None) -> list[str]:
    """Every model for a provider, including ones excluded from default failover."""
    provider = provider_for_base(base)
    return [] if provider is None else [m.value for m in provider.models]


#: Models that must not be used as a failover candidate for a given base:
#: they are either cross-provider or unusable at the app's output cap.
def candidates_for_base(base: str | None, *, verified_only: bool = False) -> list[str]:
    """Ordered failover models for a provider base.

    Only models from the same provider are eligible — a SandBase model id sent to
    Google (or vice versa) 404s. When the base is unknown, the primary alone
    is used, matching the previous behaviour of never guessing a provider.

    ``verified_only`` drops models that never produced a complete reply at any
    measured cap. Every failover attempt is still a real request against the
    provider's quota, so trying a reasoning model that is known to spend the
    budget on hidden thinking burns quota and returns nothing. The default
    failover chain asks for verified models only, while an explicit user list
    is validated against the full catalog so that a deliberate choice is never
    silently dropped.
    """
    provider_id = PROVIDER_BY_BASE.get((base or "").strip().rstrip("/"))
    if not provider_id:
        return []
    provider = next(p for p in PROVIDERS if p.id == provider_id)
    return [m.value for m in provider.models if (m.usable or not verified_only) and m.failover_safe]


def output_cap_for(base: str | None, model: str | None, default: int) -> int:
    """Output-token budget to use for one model.

    Models measured to need more room than the default get their own cap, so a
    reasoning model can finish its JSON without inflating every other request.
    Unknown models and unverified ones keep the caller's default.
    """
    provider = provider_for_base(base)
    if provider is None:
        return default
    for entry in provider.models:
        if entry.value == (model or "").strip() and entry.usable:
            return max(default, entry.verified_at or 0)
    return default


def provider_for_base(base: str | None) -> Provider | None:
    """The provider that serves ``base``, or None for an unknown base."""
    provider_id = PROVIDER_BY_BASE.get((base or "").strip().rstrip("/"))
    if not provider_id:
        return None
    return next(p for p in PROVIDERS if p.id == provider_id)
