"use client";

import { useCallback, useEffect, useState } from "react";
import { NotificationChannelsPanel } from "@/components/notification-channels";
import { TeamInvites } from "@/components/team-invites";
import { WorkspaceKeys } from "@/components/workspace-keys";
import { WorkspaceMembers } from "@/components/workspace-members";
import { ConfirmButton } from "@/components/confirm-dialog";
import {
  Badge,
  Button,
  Card,
  CopyButton,
  ErrorBox,
  Input,
  Label,
  PageHeader,
  SectionTitle,
  Select,
} from "@/components/ui";
import { api, type MeResponse } from "@/lib/api";
import { useToast } from "@/components/toasts";
import { useSession } from "@/components/providers";
import type {
  ApiKeyRow,
  WebhookDelivery,
  WebhookOut,
  WorkspaceSettings,
} from "@/lib/types";
import { config } from "@/lib/config";
import { ensureWorkspace, getCachedMe, switchWorkspace } from "@/lib/workspace";
import { fetchCached, invalidateCachePrefix, readCache, writeCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";

/** "14:00 UTC" rendered in the visitor's timezone, e.g. "9:00 AM". */
function localHourLabel(hourUtc: number): string {
  try {
    const d = new Date();
    d.setUTCHours(hourUtc, 0, 0, 0);
    return new Intl.DateTimeFormat(undefined, {
      hour: "numeric",
      minute: "2-digit",
    }).format(d);
  } catch {
    return `${String(hourUtc).padStart(2, "0")}:00`;
  }
}

function isValidHttpsUrl(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

export default function SettingsPage() {
  usePageTitle("Settings");

  const toast = useToast();
  const { githubOAuthEnabled } = useSession();
  const initialWs = readCache<string>("activeWorkspaceId")?.data ?? "";
  const initialMe = readCache<MeResponse>(cacheKeys.me())?.data ?? null;
  const initialHealth = readCache<string>(cacheKeys.health())?.data ?? "…";
  const initialWorkspace = initialWs
    ? readCache<Awaited<ReturnType<typeof api.getWorkspace>>>(cacheKeys.workspace(initialWs))?.data
    : undefined;
  const initialKeySettings = initialWs
    ? readCache<WorkspaceSettings>(cacheKeys.workspaceSettings(initialWs))?.data ?? null
    : null;

  const [workspaceId, setWorkspaceId] = useState(initialWs);
  const [wsDraft, setWsDraft] = useState(initialWs);
  const [me, setMe] = useState<MeResponse | null>(initialMe);
  const [error, setError] = useState<string | null>(null);
  const [apiStatus, setApiStatus] = useState<string>(initialHealth);
  const [digestCadence, setDigestCadence] = useState(initialWorkspace?.digest_cadence || "none");
  const [digestHour, setDigestHour] = useState(initialWorkspace?.digest_hour_utc ?? 14);
  const [aiEnabled, setAiEnabled] = useState(initialWorkspace ? initialWorkspace.ai_summaries_enabled !== false : true);
  const [savingPrefs, setSavingPrefs] = useState(false);
  const [keySettings, setKeySettings] = useState<WorkspaceSettings | null>(initialKeySettings);
  const [wsError, setWsError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    fetchCached(
      cacheKeys.health(),
      () => api.health().then((h) => `${h.status} v${h.version}`),
      { maxAgeMs: 30_000 },
    )
      .then((s) => { if (!cancelled) setApiStatus(s); })
      .catch(() => { if (!cancelled) setApiStatus("unreachable"); });

    getCachedMe({ maxAgeMs: 30_000 })
      .then((m) => { if (!cancelled) setMe(m); })
      .catch(() => { if (!cancelled) setMe(null); });

    ensureWorkspace()
      .then((id) => {
        if (!cancelled) {
          setWsError(null);
          setWorkspaceId(id);
        }
      })
      .catch((e) => {
        if (!cancelled) {
          setWsError(e instanceof Error ? e.message : "Could not load workspace.");
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!workspaceId) return;
    let cancelled = false;
    Promise.allSettled([
      fetchCached(cacheKeys.workspace(workspaceId), () => api.getWorkspace(workspaceId), {
        maxAgeMs: 5_000,
      }),
      fetchCached(
        cacheKeys.workspaceSettings(workspaceId),
        () => api.getWorkspaceSettings(workspaceId),
        { maxAgeMs: 5_000 },
      ),
    ]).then(([wsRes, settingsRes]) => {
      if (cancelled) return;
      if (wsRes.status === "fulfilled") {
        const ws = wsRes.value;
        setDigestCadence(ws.digest_cadence || "none");
        setDigestHour(ws.digest_hour_utc ?? 14);
        setAiEnabled(ws.ai_summaries_enabled !== false);
      }
      if (settingsRes.status === "fulfilled") {
        setKeySettings(settingsRes.value);
      } else {
        setKeySettings(null);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [workspaceId]);

  async function seed() {
    setError(null);
    try {
      const s = await api.seed();
      switchWorkspace(s.workspace_id);
      setWorkspaceId(s.workspace_id);
      setWsDraft(s.workspace_id);
      toast.success("Workspace seeded", `${s.workspace_id} for ${s.email}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Seed failed");
    }
  }

  function saveWorkspace() {
    const trimmed = wsDraft.trim();
    if (!trimmed) return;
    switchWorkspace(trimmed);
    setWorkspaceId(trimmed);
    toast.success("Workspace ID saved in this browser.");
  }
  async function savePrefs() {
    if (!workspaceId) return;
    setSavingPrefs(true);
    setError(null);
    try {
      const updated = await api.updateWorkspace(workspaceId, {
        digest_cadence: digestCadence,
        digest_hour_utc: digestHour,
        ai_summaries_enabled: aiEnabled,
      });
      writeCache(cacheKeys.workspace(workspaceId), updated);
      invalidateCachePrefix(cacheKeys.workspaceSettings(workspaceId));
      try {
        const freshSettings = await api.getWorkspaceSettings(workspaceId);
        writeCache(cacheKeys.workspaceSettings(workspaceId), freshSettings);
        setKeySettings(freshSettings);
      } catch {
        setKeySettings((prev) =>
          prev
            ? {
                ...prev,
                ai_summaries_enabled: updated.ai_summaries_enabled,
                ai_assistant_available: updated.ai_summaries_enabled
                  ? prev.ai_assistant_available
                  : false,
              }
            : prev,
        );
      }
      toast.success("Preferences saved");
    } catch (e) {
      const msg = e instanceof Error ? e.message : "Failed to save preferences";
      setError(msg);
    } finally {
      setSavingPrefs(false);
    }
  }

  return (
    <div className="mx-auto max-w-4xl">
      <PageHeader
        title="Settings"
        description="Manage workspace preferences, notifications, team access, and integrations."
      />
      {error ? <ErrorBox message={error} /> : null}

      <div className="space-y-4">
        {workspaceId ? (
          <Card className="space-y-4">
            <SectionTitle>Preferences</SectionTitle>
            <div>
              <Label htmlFor="digest">Email/Slack digest</Label>
              <Select
                id="digest"
                value={digestCadence}
                disabled={savingPrefs}
                aria-describedby="digest-hint"
                onChange={(e) => setDigestCadence(e.target.value)}
              >
                <option value="none">Off</option>
                <option value="daily">Daily</option>
                <option value="weekly">Weekly (Mondays)</option>
              </Select>
              <p id="digest-hint" className="mt-1 text-xs text-[var(--ink-subtle)]">
                {keySettings?.as_resend_api_key
                  ? "Digest emails send from your workspace sender (AI and email providers below)."
                  : "Digest emails send from the global default sender — set a workspace Resend key below to use your own domain."}
              </p>
            </div>
            <div>
              <Label htmlFor="hour">Digest hour (UTC)</Label>
              <Select
                id="hour"
                value={digestHour}
                disabled={savingPrefs}
                aria-describedby="hour-hint"
                onChange={(e) => setDigestHour(Number(e.target.value))}
              >
                {Array.from({ length: 24 }, (_, h) => (
                  <option key={h} value={h}>
                    {`${String(h).padStart(2, "0")}:00`}
                  </option>
                ))}
              </Select>
              <p id="hour-hint" className="mt-1 text-xs text-[var(--ink-subtle)]" suppressHydrationWarning>
                Sent at {String(digestHour).padStart(2, "0")}:00 UTC ({localHourLabel(digestHour)} your time).
              </p>
            </div>
            <label
              htmlFor="ai"
              className="flex cursor-pointer items-center gap-2.5 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2.5 text-sm text-[var(--ink)] transition hover:border-[var(--hairline-strong)]"
            >
              <input
                id="ai"
                type="checkbox"
                checked={aiEnabled}
                disabled={savingPrefs}
                aria-describedby="ai-hint"
                onChange={(e) => setAiEnabled(e.target.checked)}
                className="h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
              />
              AI summaries &amp; categories
            </label>
            <p id="ai-hint" className="text-xs text-[var(--ink-subtle)]">
              {keySettings?.llm_key_invalid
                ? "Your stored workspace LLM key could not be decrypted — AI calls are paused until you re-enter or remove it below."
                : keySettings?.llm_using_workspace_key
                  ? `AI summaries use your workspace key (${keySettings.llm_model || "custom model"} via AI and email providers below).`
                  : "AI summaries use the global server key when configured — set your own LLM key below to override it. Optional LLM; heuristic if no key."}
            </p>
            <Button type="button" disabled={savingPrefs} onClick={savePrefs}>
              {savingPrefs ? "Saving…" : "Save preferences"}
            </Button>
          </Card>
        ) : null}

        <section className="space-y-3">
          <SectionTitle>AI and email providers</SectionTitle>
          {workspaceId ? (
            <WorkspaceKeys
              key={workspaceId}
              workspaceId={workspaceId}
              onSettingsChange={setKeySettings}
            />
          ) : wsError ? (
            <ErrorBox message={wsError} />
          ) : (
            <Card>
              <p className="text-sm text-[var(--ink-subtle)]">Loading workspace…</p>
            </Card>
          )}
        </section>

        {workspaceId ? (
          <section className="space-y-3">
            <SectionTitle>Notifications</SectionTitle>
            <NotificationChannelsPanel key={workspaceId} workspaceId={workspaceId} />
          </section>
        ) : null}

        {workspaceId ? (
          <section className="space-y-3">
            <SectionTitle>Team access</SectionTitle>
            <TeamInvites key={workspaceId} workspaceId={workspaceId} />
            <WorkspaceMembers key={workspaceId} workspaceId={workspaceId} />
          </section>
        ) : null}

        {workspaceId ? (
          <section className="space-y-3">
            <SectionTitle>Integrations</SectionTitle>
            <EnterprisePanel key={workspaceId} workspaceId={workspaceId} />
          </section>
        ) : null}

        <Card>
          <details className="group">
            <summary className="flex cursor-pointer list-none items-center justify-between gap-3 [&::-webkit-details-marker]:hidden">
              <span className="section-label">Advanced</span>
              <span className="text-xs text-[var(--ink-subtle)] transition group-open:hidden">
                Technical details and developer tools
              </span>
            </summary>
            <div className="mt-3 space-y-3">
              <div className="grid gap-3 sm:grid-cols-2">
                <Card>
                  <p className="section-label">API</p>
                  <p className="mt-2 truncate text-sm font-medium text-[var(--fg)]">{config.apiBaseUrl}</p>
                  <p className="mt-1 text-xs text-[var(--ink-subtle)]">
                    Health:{" "}
                    <span
                      className={
                        /^ok(?:\s|$)/.test(apiStatus)
                          ? "text-emerald-600 dark:text-emerald-400"
                          : apiStatus === "…"
                            ? "text-[var(--ink-subtle)]"
                            : "text-rose-600 dark:text-rose-400"
                      }
                    >
                      {apiStatus}
                    </span>
                  </p>
                </Card>
                <Card>
                  <p className="section-label">Authentication</p>
                  <p className="mt-2 text-sm font-medium text-[var(--fg)]">
                    {githubOAuthEnabled ? "GitHub OAuth (session cookie)" : "Internal token (dev)"}
                  </p>
                  {me ? (
                    <p className="mt-1 truncate text-xs text-[var(--ink-muted)]">
                      {me.github_login ? `@${me.github_login} · ` : ""}
                      {me.email ?? "No user email"}
                    </p>
                  ) : null}
                </Card>
              </div>
              {config.devModeEnabled && !githubOAuthEnabled ? (
                <>
                  <div>
                    <Label htmlFor="ws">Active workspace ID</Label>
                    <Input
                      id="ws"
                      name="workspace_id"
                      autoComplete="off"
                      spellCheck={false}
                      value={wsDraft}
                      onChange={(e) => setWsDraft(e.target.value)}
                      placeholder="UUID"
                      className="font-mono text-xs"
                    />
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <Button type="button" onClick={saveWorkspace}>
                      Save workspace
                    </Button>
                    <Button type="button" variant="secondary" onClick={seed}>
                      Seed dev workspace
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      onClick={async () => {
                        try {
                          const id = await ensureWorkspace();
                          setWorkspaceId(id);
                          setWsDraft(id);
                          toast.success("Workspace resolved", `Using workspace ${id}`);
                          setMe(await api.me());
                        } catch (e) {
                          setError(e instanceof Error ? e.message : "Failed");
                        }
                      }}
                    >
                      Ensure workspace
                    </Button>
                  </div>
                </>
              ) : null}
            </div>
          </details>
        </Card>
      </div>
    </div>
  );
}

/** Shared style for inline "loading" / empty placeholders. */
const EMPTY_PLACEHOLDER =
  "rounded-[8px] border border-dashed border-[var(--hairline-strong)] px-3 py-6 text-center text-xs text-[var(--ink-subtle)]";

function SecretRevealBox({
  label,
  value,
  onDismiss,
}: {
  label: string;
  value: string;
  onDismiss?: () => void;
}) {
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-3">
        <p className="text-xs font-semibold text-amber-700 dark:text-amber-300">
          {label}
        </p>
        <div className="flex items-center gap-1.5">
          <CopyButton text={value} />
          {onDismiss ? (
            <Button type="button" variant="ghost" size="sm" onClick={onDismiss}>
              Dismiss
            </Button>
          ) : null}
        </div>
      </div>
      <p className="break-all rounded-lg border border-amber-500/30 bg-amber-500/15 p-3 font-mono text-xs text-amber-700 dark:border-amber-500/20 dark:bg-amber-500/10 dark:text-amber-200">
        {value}
      </p>
    </div>
  );
}

async function fetchCachedPanelList<T>(
  key: string,
  fetcher: () => Promise<T>,
  force: boolean,
  setLoading: (loading: boolean) => void,
  setData: (items: T) => void,
  onError?: (message: string) => void,
) {
  setLoading(true);
  try {
    setData(await fetchCached(key, fetcher, { force, maxAgeMs: force ? 0 : 5_000 }));
  } catch (e) {
    onError?.(e instanceof Error ? e.message : "Could not load data.");
  } finally {
    setLoading(false);
  }
}

/** Optional tools for solo use — billing/plan upgrades are skipped. */
function EnterprisePanel({ workspaceId }: { workspaceId: string }) {
  const toast = useToast();
  const initialKeys = readCache<ApiKeyRow[]>(cacheKeys.apiKeys(workspaceId))?.data;
  const initialWebhooks = readCache<WebhookOut[]>(cacheKeys.webhooks(workspaceId))?.data;
  const initialDeliveries = readCache<WebhookDelivery[]>(cacheKeys.webhookDeliveries(workspaceId))?.data;

  const [apiKeyName, setApiKeyName] = useState("default");
  const [apiKeyRole, setApiKeyRole] = useState<"viewer" | "member" | "admin">("viewer");
  const [apiKey, setApiKey] = useState<string | null>(null);
  const [apiKeys, setApiKeys] = useState<ApiKeyRow[]>(initialKeys ?? []);
  const [apiKeysLoading, setApiKeysLoading] = useState(false);

  const [webhookSecret, setWebhookSecret] = useState<string | null>(null);
  const [webhookUrl, setWebhookUrl] = useState("");
  const [webhooks, setWebhooks] = useState<WebhookOut[]>(initialWebhooks ?? []);
  const [webhooksLoading, setWebhooksLoading] = useState(false);

  const [err, setErr] = useState<string | null>(null);
  const [creatingKey, setCreatingKey] = useState(false);
  const [keyNameError, setKeyNameError] = useState(false);
  const [creatingWebhook, setCreatingWebhook] = useState(false);

  const [deliveries, setDeliveries] = useState<WebhookDelivery[]>(initialDeliveries ?? []);
  const [deliveriesLoading, setDeliveriesLoading] = useState(false);
  const [retryingId, setRetryingId] = useState<string | null>(null);

  const loadApiKeys = useCallback(
    (force = false) =>
      fetchCachedPanelList(
        cacheKeys.apiKeys(workspaceId),
        () => api.listApiKeys(workspaceId),
        force,
        setApiKeysLoading,
        setApiKeys,
        setErr,
      ),
    [workspaceId],
  );

  async function deleteApiKey(keyId: string) {
    setErr(null);
    try {
      await api.deleteApiKey(workspaceId, keyId);
      const current = readCache<ApiKeyRow[]>(cacheKeys.apiKeys(workspaceId))?.data ?? apiKeys;
      writeCache(
        cacheKeys.apiKeys(workspaceId),
        current.filter((k) => k.id !== keyId),
      );
      setApiKeys((prev) => prev.filter((k) => k.id !== keyId));
      toast.success("API key revoked");
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to revoke API key");
    }
  }

  const loadWebhooks = useCallback(
    (force = false) =>
      fetchCachedPanelList(
        cacheKeys.webhooks(workspaceId),
        () => api.listWebhooks(workspaceId),
        force,
        setWebhooksLoading,
        setWebhooks,
        setErr,
      ),
    [workspaceId],
  );

  async function deleteWebhook(endpointId: string) {
    setErr(null);
    try {
      await api.deleteWebhook(workspaceId, endpointId);
      const current = readCache<WebhookOut[]>(cacheKeys.webhooks(workspaceId))?.data ?? webhooks;
      writeCache(
        cacheKeys.webhooks(workspaceId),
        current.filter((w) => w.id !== endpointId),
      );
      setWebhooks((prev) => prev.filter((w) => w.id !== endpointId));
      toast.success("Webhook deleted");
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to delete webhook");
    }
  }

  const loadDeliveries = useCallback(
    (force = false) =>
      fetchCachedPanelList(
        cacheKeys.webhookDeliveries(workspaceId),
        () => api.listWebhookDeliveries(workspaceId, { limit: 50 }),
        force,
        setDeliveriesLoading,
        setDeliveries,
      ),
    [workspaceId],
  );

  useEffect(() => {
    if (workspaceId) {
      // Defer the loaders so the effect body has no synchronous state updates.
      queueMicrotask(() => {
        void loadApiKeys();
        void loadWebhooks();
        void loadDeliveries();
      });
    }
  }, [workspaceId, loadApiKeys, loadWebhooks, loadDeliveries]);

  async function retry(deliveryId: string) {
    setRetryingId(deliveryId);
    setErr(null);
    try {
      const res = await api.retryWebhookDelivery(workspaceId, deliveryId);
      if (res.retried) {
        toast.success("Webhook delivery re-enqueued");
      } else {
        setErr(res.message || "Delivery is not retryable");
      }
      await loadDeliveries(true);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Retry failed");
    } finally {
      setRetryingId(null);
    }
  }

  return (
    <div className="space-y-4">
      <p className="text-xs text-[var(--ink-subtle)]">
        Connect scripts and services with API keys or signed webhooks.
      </p>
      {err ? <ErrorBox message={err} /> : null}

      {/* API Keys Panel */}
      <Card className="space-y-4">
        <div className="flex items-center justify-between">
          <p className="section-label">API keys</p>
          <Button type="button" variant="secondary" size="sm" disabled={apiKeysLoading} onClick={() => loadApiKeys(true)}>
            {apiKeysLoading ? "Loading…" : "Refresh"}
          </Button>
        </div>

        <form
          className="flex flex-wrap items-end gap-2"
          onSubmit={async (e) => {
            e.preventDefault();
            if (!apiKeyName.trim()) {
              setKeyNameError(true);
              return;
            }
            setKeyNameError(false);
            setErr(null);
            setCreatingKey(true);
            try {
              const r = await api.createApiKey(workspaceId, apiKeyName.trim(), apiKeyRole);
              setApiKey(r.raw_key);
              toast.success(
                "API key created",
                "Copy it now — it will not be shown again.",
              );
              await loadApiKeys(true);
            } catch (e) {
              setErr(e instanceof Error ? e.message : "API key failed");
            } finally {
              setCreatingKey(false);
            }
          }}
        >
          <div className="min-w-48 flex-1">
            <Label htmlFor="key-name">Key label</Label>
            <Input
              id="key-name"
              name="api_key_name"
              autoComplete="off"
              placeholder="e.g. CI/CD or CLI"
              value={apiKeyName}
              aria-invalid={keyNameError || undefined}
              aria-describedby={keyNameError ? "key-name-error" : undefined}
              onChange={(e) => {
                setApiKeyName(e.target.value);
                setKeyNameError(false);
              }}
            />
            {keyNameError ? (
              <p id="key-name-error" className="mt-1 text-xs text-rose-600 dark:text-rose-400">
                Enter a key label.
              </p>
            ) : null}
          </div>
          <div className="min-w-36">
            <Label htmlFor="key-role">Role</Label>
            <Select
              id="key-role"
              name="api_key_role"
              value={apiKeyRole}
              onChange={(e) => setApiKeyRole(e.target.value as "viewer" | "member" | "admin")}
            >
              <option value="viewer">Viewer (read-only)</option>
              <option value="member">Member</option>
              <option value="admin">Admin</option>
            </Select>
          </div>
          <Button type="submit" disabled={creatingKey}>
            {creatingKey ? "Creating…" : "Create API key"}
          </Button>
        </form>

        {apiKey ? (
          <SecretRevealBox
            label="Save your secret key now. It will never be shown again:"
            value={apiKey}
            onDismiss={() => setApiKey(null)}
          />
        ) : null}

        <div className="space-y-2">
          {apiKeys.length === 0 ? (
            <p className={EMPTY_PLACEHOLDER}>
              {apiKeysLoading ? "Loading…" : "No API keys created yet."}
            </p>
          ) : (
            apiKeys.map((k) => (
              <div
                key={k.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2.5"
              >
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-[var(--fg)]">{k.name}</span>
                    <span className="font-mono text-xs text-[var(--ink-subtle)]">{k.key_prefix}…</span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide ${
                        k.role === "admin"
                          ? "bg-rose-500/15 text-rose-700 dark:text-rose-300"
                          : k.role === "member"
                            ? "bg-sky-500/15 text-sky-700 dark:text-sky-300"
                            : "bg-[var(--surface-3)] text-[var(--ink-subtle)]"
                      }`}
                    >
                      {k.role}
                    </span>
                  </div>
                  <p className="text-xs text-[var(--ink-subtle)]">
                    Created {new Date(k.created_at).toLocaleDateString()}
                    {k.last_used_at ? ` · Last used ${new Date(k.last_used_at).toLocaleDateString()}` : " · Never used"}
                  </p>
                </div>
                <ConfirmButton
                  variant="danger"
                  size="sm"
                  confirmLabel="Revoke"
                  title="Revoke API key?"
                  body={`Are you sure you want to revoke key "${k.name}"? Any clients using it will lose access.`}
                  onConfirm={() => deleteApiKey(k.id)}
                >
                  Revoke
                </ConfirmButton>
              </div>
            ))
          )}
        </div>
      </Card>

      {/* Webhooks Panel */}
      <Card className="space-y-4">
        <div className="flex items-center justify-between">
          <p className="section-label">Outbound webhooks</p>
          <Button type="button" variant="secondary" size="sm" disabled={webhooksLoading} onClick={() => loadWebhooks(true)}>
            {webhooksLoading ? "Loading…" : "Refresh"}
          </Button>
        </div>

        <form
          onSubmit={async (e) => {
            e.preventDefault();
            if (!isValidHttpsUrl(webhookUrl)) {
              setErr("Enter an https:// webhook URL first.");
              return;
            }
            setErr(null);
            setCreatingWebhook(true);
            try {
              const r = await api.createWebhook(workspaceId, webhookUrl.trim());
              setWebhookSecret(r.secret);
              toast.success("Webhook created", "Store the signing secret securely.");
              setWebhookUrl("");
              await loadWebhooks(true);
            } catch (e) {
              setErr(e instanceof Error ? e.message : "Webhook failed");
            } finally {
              setCreatingWebhook(false);
            }
          }}
        >
          <Label htmlFor="wh">Webhook URL (https)</Label>
          <div className="mt-1 flex gap-2">
            <Input
              id="wh"
              name="webhook_url"
              type="url"
              autoComplete="off"
              spellCheck={false}
              placeholder="https://example.com/webhooks/web-observer"
              value={webhookUrl}
              aria-describedby="wh-hint"
              aria-invalid={
                webhookUrl.trim() !== "" && !isValidHttpsUrl(webhookUrl)
                  ? true
                  : undefined
              }
              onChange={(e) => setWebhookUrl(e.target.value)}
            />
            <Button type="submit" disabled={creatingWebhook}>
              {creatingWebhook ? "Adding…" : "Add webhook"}
            </Button>
          </div>
          {!isValidHttpsUrl(webhookUrl) ? (
            <p id="wh-hint" className="mt-1 text-xs text-[var(--ink-subtle)]">
              Must be a valid https:// URL to be enabled.
            </p>
          ) : null}
        </form>

        {webhookSecret ? (
          <SecretRevealBox
            label="Webhook signing secret (used for X-MTW-Signature HMAC):"
            value={webhookSecret}
            onDismiss={() => setWebhookSecret(null)}
          />
        ) : null}

        <div className="space-y-2">
          {webhooks.length === 0 ? (
            <p className={EMPTY_PLACEHOLDER}>
              {webhooksLoading ? "Loading…" : "No webhooks registered yet."}
            </p>
          ) : (
            webhooks.map((w) => (
              <div
                key={w.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2.5"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <Badge tone={w.enabled ? "success" : "neutral"}>{w.enabled ? "Active" : "Disabled"}</Badge>
                    <span className="truncate font-mono text-xs text-[var(--fg)]">{w.url}</span>
                  </div>
                  <p className="mt-0.5 text-xs text-[var(--ink-subtle)]">
                    Added {new Date(w.created_at).toLocaleDateString()}
                  </p>
                </div>
                <ConfirmButton
                  variant="danger"
                  size="sm"
                  confirmLabel="Delete"
                  title="Delete webhook?"
                  body="Are you sure you want to delete this webhook endpoint?"
                  onConfirm={() => deleteWebhook(w.id)}
                >
                  Delete
                </ConfirmButton>
              </div>
            ))
          )}
        </div>
      </Card>

      {/* Webhook Deliveries Log */}
      <Card className="space-y-3">
        <div className="flex items-center justify-between gap-3">
          <p className="section-label">Webhook deliveries</p>
          <Button type="button" variant="secondary" size="sm" disabled={deliveriesLoading} onClick={() => loadDeliveries(true)}>
            {deliveriesLoading ? "Loading…" : "Refresh"}
          </Button>
        </div>
        <p className="text-xs text-[var(--ink-subtle)]">
          Outbound change webhooks and their delivery status. Retry re-sends a failed or stuck delivery.
        </p>
        <div className="space-y-2">
          {deliveries.length === 0 ? (
            <p className={EMPTY_PLACEHOLDER}>
              {deliveriesLoading
                ? "Loading…"
                : "No deliveries yet. Click Refresh after change events fire."}
            </p>
          ) : (
            deliveries.map((d) => (
              <div
                key={d.id}
                title={`Delivery ${d.id}`}
                className="flex flex-wrap items-start justify-between gap-3 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3.5 py-3"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone={d.status === "sent" ? "success" : d.status === "failed" ? "danger" : "warn"}>
                      {d.status}
                    </Badge>
                    <span className="text-sm font-medium text-[var(--fg)]">{d.event_type}</span>
                  </div>
                  {d.last_error ? (
                    <p className="mt-1 line-clamp-2 text-xs text-rose-600 dark:text-rose-400">{d.last_error}</p>
                  ) : null}
                  <p className="mt-1 text-xs tabular-nums text-[var(--ink-subtle)]" suppressHydrationWarning>
                    Attempts: {d.attempts}
                    {d.response_code != null ? ` · HTTP ${d.response_code}` : ""} ·{" "}
                    {new Intl.DateTimeFormat(undefined, {
                      dateStyle: "medium",
                      timeStyle: "short",
                    }).format(new Date(d.created_at))}
                  </p>
                </div>
                {d.status !== "sent" ? (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    disabled={retryingId === d.id}
                    onClick={() => retry(d.id)}
                  >
                    {retryingId === d.id ? "Retrying…" : "Retry"}
                  </Button>
                ) : null}
              </div>
            ))
          )}
        </div>
      </Card>
    </div>
  );
}
