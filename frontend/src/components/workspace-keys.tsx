"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Button, Card, Input, Label, SectionTitle, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fetchCached, readCache, writeCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import type { CatalogProvider, ModelCatalog, WorkspaceSettings } from "@/lib/types";

// The selectable models come from the server catalog
// (GET /api/v1/model-catalog), which is the single source of truth shared with
// the backend's failover logic. Nothing about the provider list is hard-coded
// here, so the picker cannot drift from what the backend will actually try.
const OPENAI_BASE = "https://api.openai.com/v1";

function normalizeBase(base: string | null | undefined): string {
  return (base || "").trim().replace(/\/+$/, "");
}

export function WorkspaceKeys({ workspaceId }: { workspaceId: string }) {
  const initialSettings = workspaceId
    ? readCache<WorkspaceSettings>(cacheKeys.workspaceSettings(workspaceId))?.data ?? null
    : null;
  const initialCatalog = readCache<ModelCatalog>(cacheKeys.modelCatalog())?.data ?? null;

  const [settings, setSettings] = useState<WorkspaceSettings | null>(initialSettings);
  const [catalog, setCatalog] = useState<ModelCatalog | null>(initialCatalog);
  const [llmKey, setLlmKey] = useState("");
  const [clearLlmKey, setClearLlmKey] = useState(false);
  const [llmBase, setLlmBase] = useState(initialSettings?.llm_api_base ?? "");
  const [llmModel, setLlmModel] = useState(initialSettings?.llm_model ?? "");
  const [resendKey, setResendKey] = useState("");
  const [clearResendKey, setClearResendKey] = useState(false);
  const [emailFrom, setEmailFrom] = useState(initialSettings?.email_from ?? "");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [forceCustom, setForceCustom] = useState(false);
  const [forceCustomBase, setForceCustomBase] = useState(false);
  const dirtyRef = useRef({ llmBase: false, llmModel: false, emailFrom: false });

  // The provider whose base URL matches the current selection. Models are
  // filtered to that provider so a model id is never paired with a base that
  // does not serve it. Unknown bases (e.g. OpenAI or custom gateways) return
  // null instead of falling back to Kilo models.
  const provider = useMemo<CatalogProvider | null>(() => {
    if (!catalog) return null;
    const base = normalizeBase(llmBase);
    if (!base) return catalog.providers[0] ?? null;
    return catalog.providers.find((p) => normalizeBase(p.base) === base) ?? null;
  }, [catalog, llmBase]);

  const models = useMemo(() => provider?.models ?? [], [provider]);
  const selectedModel = models.find((model) => model.value === llmModel);

  // Bases offered in the picker: every catalog provider plus first-party
  // OpenAI (which has no catalog entry because the app ships no OpenAI models).
  const basePresets = useMemo(
    () => [...(catalog?.providers ?? []).map((p) => p.base), OPENAI_BASE],
    [catalog],
  );

  const isCustomModel = Boolean(forceCustom || (llmModel && !models.some((m) => m.value === llmModel)));
  const modelSelectValue = isCustomModel ? "__custom__" : llmModel;

  const isCustomBase = Boolean(
    forceCustomBase || (llmBase && !basePresets.includes(llmBase)),
  );
  const baseSelectValue = isCustomBase ? "__custom__" : llmBase;

  useEffect(() => {
    if (!workspaceId) return;
    let cancelled = false;
    dirtyRef.current = { llmBase: false, llmModel: false, emailFrom: false };
    fetchCached(
      cacheKeys.workspaceSettings(workspaceId),
      () => api.getWorkspaceSettings(workspaceId),
      { maxAgeMs: 5_000 },
    )
      .then((s) => {
        if (cancelled) return;
        setSettings(s);
        if (!dirtyRef.current.llmBase) setLlmBase(s.llm_api_base ?? "");
        if (!dirtyRef.current.llmModel) setLlmModel(s.llm_model ?? "");
        if (!dirtyRef.current.emailFrom) setEmailFrom(s.email_from ?? "");
      })
      .catch(() => {
        if (!cancelled) setErr("Could not load workspace settings.");
      });
    return () => {
      cancelled = true;
    };
  }, [workspaceId]);

  useEffect(() => {
    let cancelled = false;
    fetchCached(
      cacheKeys.modelCatalog(),
      () => api.getModelCatalog(),
      { maxAgeMs: 60_000 },
    )
      .then((c) => {
        if (!cancelled) setCatalog(c);
      })
      .catch(() => {
        if (!cancelled) setErr("Could not load the model catalog.");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // `isCustomModel` / `isCustomBase` already derive the custom state from the
  // current values, so no effect is needed to mirror them into `forceCustom`.
  if (!settings) {
    return (
      <Card>
        <SectionTitle>Bring-your-own keys</SectionTitle>
        <p className="text-sm text-[var(--ink-subtle)]">Loading…</p>
      </Card>
    );
  }

  async function save() {
    if (!settings) return;
    setSaving(true);
    setErr(null);
    setMsg(null);
    try {
      const body: Record<string, string | undefined> = {};
      const removingLlmKey = Boolean(clearLlmKey && settings.as_llm_api_key && !llmKey.trim());
      if (llmKey.trim()) {
        body.llm_api_key = llmKey.trim();
        // A workspace key must always be paired with an explicit base, even
        // when the picker still shows "use server default".
        const effectiveBase = llmBase.trim() || settings.llm_api_base || "";
        if (!effectiveBase) {
          setErr("Select or enter an LLM base URL to pair with your workspace API key.");
          return;
        }
        body.llm_api_base = effectiveBase;
        if ((llmModel.trim() || "") !== (settings.llm_model || "")) {
          body.llm_model = llmModel.trim();
        }
      } else if (removingLlmKey) {
        body.llm_api_key = "";
      } else {
        if ((llmBase.trim() || "") !== (settings.llm_api_base || "")) {
          body.llm_api_base = llmBase.trim();
        }
        if ((llmModel.trim() || "") !== (settings.llm_model || "")) {
          body.llm_model = llmModel.trim();
        }
      }
      const hasEffectiveLlmKey =
        Boolean(llmKey.trim()) || (settings.as_llm_api_key && !clearLlmKey);
      const hasLlmOverride = Boolean(
        !removingLlmKey && ((body.llm_api_base || "").trim() || (body.llm_model || "").trim()),
      );
      if (hasLlmOverride && !hasEffectiveLlmKey) {
        setErr(
          "Enter a workspace LLM API key to save a custom LLM base URL or model override.",
        );
        return;
      }
      const resolvedBase = normalizeBase(body.llm_api_base ?? llmBase ?? settings.llm_api_base);
      const isCatalogBase = Boolean(
        catalog?.providers.some((p) => normalizeBase(p.base) === resolvedBase),
      );
      const resolvedModel = (body.llm_model ?? llmModel).trim();
      if (
        hasEffectiveLlmKey &&
        resolvedBase &&
        !isCatalogBase &&
        (Boolean(llmKey.trim()) || "llm_api_base" in body || "llm_model" in body) &&
        !resolvedModel
      ) {
        setErr("Enter an LLM model ID supported by this custom or OpenAI provider base.");
        return;
      }
      if (resendKey.trim()) body.resend_api_key = resendKey.trim();
      else if (clearResendKey && settings.as_resend_api_key) body.resend_api_key = "";
      if ((emailFrom.trim() || "") !== (settings.email_from || "")) body.email_from = emailFrom.trim();
      await api.updateWorkspaceKeys(workspaceId, body);
      setMsg("Keys saved. Note: API keys are never returned by the server.");
      setLlmKey("");
      setClearLlmKey(false);
      setResendKey("");
      setClearResendKey(false);
      setForceCustom(false);
      setForceCustomBase(false);
      const fresh = await api.getWorkspaceSettings(workspaceId);
      writeCache(cacheKeys.workspaceSettings(workspaceId), fresh);
      dirtyRef.current = { llmBase: false, llmModel: false, emailFrom: false };
      setSettings(fresh);
      setLlmBase(fresh.llm_api_base ?? "");
      setLlmModel(fresh.llm_model ?? "");
      setEmailFrom(fresh.email_from ?? "");
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to save keys");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <SectionTitle>Bring-your-own keys</SectionTitle>
        <span className="text-xs text-[var(--ink-subtle)]">per workspace</span>
      </div>
      <p className="text-xs text-[var(--ink-subtle)]">
        Set your own LLM and Resend keys in Settings that override the server defaults
        (webdog.ai-style managed-or-self-serve). Stored keys are only ever returned as a
        “is set” flag, never revealed.
      </p>

      <div className="grid gap-3 sm:grid-cols-2">
        <div>
          <div className="flex items-center justify-between">
            <Label htmlFor="wk-llm-api-key">LLM API key</Label>
            {settings.as_llm_api_key && !llmKey.trim() ? (
              <button
                type="button"
                onClick={() => setClearLlmKey((v) => !v)}
                className="text-[11px] text-[var(--ink-subtle)] underline hover:text-[var(--danger)]"
              >
                {clearLlmKey ? "Undo remove" : "Remove key"}
              </button>
            ) : null}
          </div>
          <Input
            id="wk-llm-api-key"
            name="llm_api_key"
            type="password"
            spellCheck={false}
            placeholder={
              clearLlmKey
                ? "(will be removed on save)"
                : settings.as_llm_api_key
                  ? "•••••••• (set - type to replace)"
                  : "sk-…"
            }
            value={llmKey}
            onChange={(e) => {
              setLlmKey(e.target.value);
              if (e.target.value.trim()) setClearLlmKey(false);
            }}
            autoComplete="off"
          />
        </div>
        <div>
          <div className="flex items-center justify-between">
            <Label htmlFor="wk-resend-api-key">Resend API key (email)</Label>
            {settings.as_resend_api_key && !resendKey.trim() ? (
              <button
                type="button"
                onClick={() => setClearResendKey((v) => !v)}
                className="text-[11px] text-[var(--ink-subtle)] underline hover:text-[var(--danger)]"
              >
                {clearResendKey ? "Undo remove" : "Remove key"}
              </button>
            ) : null}
          </div>
          <Input
            id="wk-resend-api-key"
            name="resend_api_key"
            type="password"
            spellCheck={false}
            placeholder={
              clearResendKey
                ? "(will be removed on save)"
                : settings.as_resend_api_key
                  ? "•••••••• (set - type to replace)"
                  : "re_…"
            }
            value={resendKey}
            onChange={(e) => {
              setResendKey(e.target.value);
              if (e.target.value.trim()) setClearResendKey(false);
            }}
            autoComplete="off"
          />
        </div>
        <div>
          <Label htmlFor="wk-llm-api-base">LLM base URL</Label>
          <Select
            id="wk-llm-api-base"
            value={baseSelectValue}
            onChange={(e) => {
              const v = e.target.value;
              dirtyRef.current.llmBase = true;
              if (v === "__custom__") {
                setForceCustomBase(true);
                if (!isCustomBase) setLlmBase("");
                if (
                  llmModel &&
                  catalog?.providers.some((p) => p.models.some((m) => m.value === llmModel))
                ) {
                  dirtyRef.current.llmModel = true;
                  setLlmModel("");
                  setForceCustom(true);
                }
              } else {
                setForceCustomBase(false);
                setLlmBase(v);
                // A model id belongs to one provider. Drop a model that the
                // newly selected base cannot serve, so the picker never offers
                // a mismatched pair.
                const nextProvider = normalizeBase(v)
                  ? catalog?.providers.find(
                      (p) => normalizeBase(p.base) === normalizeBase(v),
                    )
                  : catalog?.providers[0];
                if (
                  llmModel &&
                  (!nextProvider || !nextProvider.models.some((m) => m.value === llmModel))
                ) {
                  dirtyRef.current.llmModel = true;
                  setLlmModel("");
                  setForceCustom(!nextProvider && Boolean(normalizeBase(v)));
                }
              }
            }}
          >
            <option value="">-- Use server default (https://api.kilo.ai/api/gateway) --</option>
            {(catalog?.providers ?? []).map((p) => (
              <option key={p.id} value={p.base}>
                {p.label} — {p.base}
              </option>
            ))}
            <option value={OPENAI_BASE}>OpenAI — {OPENAI_BASE}</option>
            <option value="__custom__">Custom…</option>
          </Select>
          {isCustomBase ? (
            <Input
              name="custom_llm_api_base"
              type="url"
              autoComplete="off"
              spellCheck={false}
              aria-label="Custom LLM base URL"
              className="mt-2"
              placeholder="https://your-gateway.example.com/v1"
              value={llmBase}
              onChange={(e) => {
                dirtyRef.current.llmBase = true;
                setLlmBase(e.target.value);
              }}
            />
          ) : null}
          <p className="mt-1 text-[11px] text-[var(--ink-subtle)]">
            Must match provider. <code>:free</code> models require Kilo Gateway. Current: {settings.llm_api_base || "—"}
          </p>
          {settings.as_llm_api_key &&
          !clearLlmKey &&
          !llmKey.trim() &&
          normalizeBase(llmBase) !== normalizeBase(settings.llm_api_base) ? (
            <p className="mt-1 text-[11px] text-[var(--warning)]">
              Changing the base URL without entering a new API key will send your existing stored key to the new host.
            </p>
          ) : null}
        </div>
        <div>
          <Label htmlFor="wk-llm-model">LLM model</Label>
          <Select
            id="wk-llm-model"
            value={modelSelectValue}
            onChange={(e) => {
              const v = e.target.value;
              dirtyRef.current.llmModel = true;
              if (v === "__custom__") {
                setForceCustom(true);
                if (!isCustomModel) setLlmModel("");
              } else {
                setForceCustom(false);
                setLlmModel(v);
              }
            }}
          >
            <option value="">-- Use server default --</option>
            {models.map((m) => (
              <option key={m.value} value={m.value} title={m.note}>
                {m.label}{m.recommended ? " — Recommended" : ""}
              </option>
            ))}
            <option value="__custom__">Custom…</option>
          </Select>
          {isCustomModel ? (
            <Input
              name="custom_llm_model"
              autoComplete="off"
              spellCheck={false}
              aria-label="Custom LLM model"
              className="mt-2"
              placeholder="custom/model-name e.g. openai/gpt-4o-mini"
              value={llmModel}
              onChange={(e) => {
                dirtyRef.current.llmModel = true;
                setLlmModel(e.target.value);
              }}
            />
          ) : null}
          <p className="mt-1 text-[11px] text-[var(--ink-subtle)]">
            {catalog === null
              ? "Loading models… "
              : provider
                ? provider.free
                  ? "Free catalog models ($0 input/output) — requires a workspace API key to override the server default. "
                  : "Your own API key — usage is billed to you. "
                : "Custom or OpenAI provider — enter a model ID supported by this base URL. "}
            {provider?.id === "kilo" ? (
              <a
                href="https://kilo.ai/landing/free-models"
                target="_blank"
                rel="noreferrer"
                className="underline hover:text-[var(--primary)]"
              >
                View live catalog
              </a>
            ) : null}
            {settings.llm_model ? ` · current: ${settings.llm_model}` : ""}
          </p>
          {selectedModel ? (
            <p className="mt-1 text-[11px] text-[var(--ink-subtle)]">
              {selectedModel.recommended ? "Recommended for this app. " : "Model note: "}
              {selectedModel.note}
            </p>
          ) : null}
          {provider?.models.some((m) => m.verified_at === null) ? (
            <p className="mt-1 text-[11px] text-[var(--ink-subtle)]">
              Models marked “needs a larger output cap” never returned a complete
              summary at any tested budget and can come back empty. Models with a
              higher cap are handled automatically.
            </p>
          ) : null}
        </div>
        <div className="sm:col-span-2">
          <Label htmlFor="wk-email-from">Email from (sender)</Label>
          <Input
            id="wk-email-from"
            name="email_from"
            type="email"
            autoComplete="off"
            spellCheck={false}
            placeholder="alerts@yourdomain.com"
            value={emailFrom}
            onChange={(e) => {
              dirtyRef.current.emailFrom = true;
              setEmailFrom(e.target.value);
            }}
          />
        </div>
      </div>

      {err ? <p className="text-sm text-[var(--danger)]">{err}</p> : null}
      {msg ? <p className="text-sm text-[var(--semantic-success)]">{msg}</p> : null}

      <div className="flex items-center gap-3">
        <Button type="button" variant="secondary" disabled={saving} onClick={save}>
          {saving ? "Saving…" : "Save keys"}
        </Button>
        <span className="text-xs text-[var(--ink-subtle)]">
          AI summaries/triage and email alerts use these when set.
        </span>
      </div>
    </Card>
  );
}
