import { getAuthToken } from "@/lib/auth-token";
import { config } from "@/lib/config";
import type {
  AlertInboxItem,
  AlertsSummary,
  ApiKeyCreated,
  ApiKeyRow,
  AuditLogRow,
  BrandInfo,
  BulkImportResponse,
  ChangeActivity,
  ChangeEvent,
  ChangeEventDetail,
  InviteCreated,
  InvitePreview,
  InviteRedeem,
  InviteRow,
  ModelCatalog,
  Monitor,
  MonitorCreateInput,
  MonitorRun,
  MonitorRunLog,
  MonitorUpdateInput,
  NotificationChannel,
  PublicShare,
  RunLogFilters,
  RunLogPage,
  ShareLinkCreated,
  ShareLinkRow,
  SitemapDiscovery,
  SitemapImportResult,
  SeedResponse,
  SelectorPreview,
  SnapshotAccess,
  Usage,
  ValueHistory,
  WebhookDelivery,
  WebhookOut,
  WorkspaceMemberRow,
  WorkspaceSettings,
} from "@/lib/types";

export type ExportFormat = "csv" | "json";

export class ApiError extends Error {
  status: number;
  body: unknown;

  constructor(status: number, message: string, body: unknown) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

export type MeResponse = {
  id: string | null;
  email: string | null;
  clerk_user_id: string | null;
  is_internal: boolean;
  workspaces: Array<{ id: string; name: string; created_at: string }>;
};

async function waitForClerkToken(maxAttempts = 30, delayMs = 100): Promise<string | null> {
  // ClerkTokenBridge may not be mounted yet on the first paint; poll briefly (~3s).
  // Each getAuthToken() itself times out so a hung Clerk getToken cannot block forever.
  for (let i = 0; i < maxAttempts; i++) {
    const token = await getAuthToken();
    if (token) return token;
    await new Promise((r) => setTimeout(r, delayMs));
  }
  return null;
}

async function authHeaders(): Promise<Record<string, string>> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };

  if (config.useClerkAuth) {
    // Never fall back to the internal token while Clerk auth is in use — that would
    // expose every workspace (including seeded "Dev Workspace") via /me and then
    // 404 on membership-scoped routes once the real JWT is used.
    const token = await waitForClerkToken();
    if (!token) {
      throw new ApiError(401, "Not signed in (missing Clerk session token)", {
        detail: "Not signed in",
      });
    }
    headers.Authorization = `Bearer ${token}`;
    return headers;
  }

  // Dev / smoke fallback (internal-token mode, never enabled in production)
  headers["X-Internal-Token"] = config.internalToken;
  return headers;
}

const FETCH_TIMEOUT_MS = 30_000;

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = await authHeaders();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
  // Honour caller abort if provided
  const parentSignal = init?.signal;
  let onParentAbort: (() => void) | undefined;
  if (parentSignal) {
    if (parentSignal.aborted) {
      controller.abort();
    } else {
      onParentAbort = () => controller.abort();
      parentSignal.addEventListener("abort", onParentAbort, { once: true });
    }
  }

  let res: Response;
  try {
    res = await fetch(`${config.apiBaseUrl}${path}`, {
      ...init,
      signal: controller.signal,
      headers: {
        ...headers,
        ...(init?.headers ?? {}),
      },
      cache: "no-store",
    });
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") {
      if (parentSignal?.aborted) throw err;
      throw new ApiError(0, `Request timed out after ${FETCH_TIMEOUT_MS / 1000}s: ${path}`, {
        detail: "timeout",
      });
    }
    throw new ApiError(
      0,
      err instanceof Error ? err.message : `Network error calling ${path}`,
      { detail: "network_error" },
    );
  } finally {
    clearTimeout(timer);
    if (parentSignal && onParentAbort) {
      parentSignal.removeEventListener("abort", onParentAbort);
    }
  }

  if (res.status === 204) {
    return undefined as T;
  }

  const text = await res.text();
  let body: unknown = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = text;
    }
  }

  if (!res.ok) {
    const message =
      typeof body === "object" && body && "detail" in body
        ? JSON.stringify((body as { detail: unknown }).detail)
        : res.statusText;
    throw new ApiError(res.status, message, body);
  }

  return body as T;
}

/**
 * Authenticated binary fetch for exports. Uses the same authHeaders() as every
 * other API call so window.open()-style URLs (which cannot carry the Clerk
 * Bearer token or the dev X-Internal-Token) are never used for protected data.
 */
async function requestBlob(path: string): Promise<Blob> {
  const headers = await authHeaders();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
  let res: Response;
  try {
    res = await fetch(`${config.apiBaseUrl}${path}`, {
      headers,
      signal: controller.signal,
      cache: "no-store",
    });
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") {
      throw new ApiError(
        0,
        `Request timed out after ${FETCH_TIMEOUT_MS / 1000}s: ${path}`,
        { detail: "timeout" },
      );
    }
    throw new ApiError(
      0,
      err instanceof Error ? err.message : `Network error calling ${path}`,
      { detail: "network_error" },
    );
  } finally {
    clearTimeout(timer);
  }

  if (!res.ok) {
    const text = await res.text();
    let body: unknown = text;
    try {
      body = JSON.parse(text);
    } catch {
      /* raw text */
    }
    const message =
      typeof body === "object" && body && "detail" in body
        ? JSON.stringify((body as { detail: unknown }).detail)
        : res.statusText;
    throw new ApiError(res.status, message, body);
  }

  return res.blob();
}

/**
 * Brand/logo asset URL for re-hosted monitor images (served via the public
 * brand-asset endpoint so they render on the dashboard and public share pages).
 */
export function brandAssetUrl(path: string | null | undefined): string | null {
  if (!path) return null;
  if (path.startsWith("http://") || path.startsWith("https://")) {
    return path;
  }
  if (path.startsWith("/")) {
    return `${config.apiBaseUrl}${path}`;
  }
  // The object key is a path with slashes; encoding each segment (not the whole
  // string) preserves them so the /api/v1/public/assets/{object_key:path} route
  // resolves correctly.
  const encoded = path
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  return `${config.apiBaseUrl}/api/v1/public/assets/${encoded}`;
}

/**
 * Screenshot object URL. When NEXT_PUBLIC_SCREENSHOT_CDN_URL is set (the R2
 * custom domain, e.g. https://screenshots.example.com), screenshot blobs load
 * straight from the CDN instead of proxying bytes through the API — the
 * screenshots bucket is public-by-key, not public-by-content. Empty or unset
 * base falls back to the regular public-assets proxy, which works for local
 * storage and when no dedicated bucket exists.
 */
export function screenshotUrl(
  path: string | null | undefined,
  signedUrl?: string | null,
): string | null {
  const base = (process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL || "").replace(/\/+$/, "");
  if (base && path) {
    if (path.startsWith("http://") || path.startsWith("https://")) return path;
    if (!path.startsWith("/")) {
      const encoded = path
        .split("/")
        .map((seg) => encodeURIComponent(seg))
        .join("/");
      return `${base}/${encoded}`;
    }
  }
  if (signedUrl) return brandAssetUrl(signedUrl);
  return brandAssetUrl(path);
}

/** GET helper for endpoints that must NOT attach API auth (public share/invite). */
async function publicGet<T>(path: string): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
  let res: Response;
  try {
    res = await fetch(`${config.apiBaseUrl}${path}`, {
      signal: controller.signal,
      cache: "no-store",
    });
  } catch (err) {
    throw new ApiError(
      0,
      err instanceof Error ? err.message : `Network error calling ${path}`,
      { detail: "network_error" },
    );
  } finally {
    clearTimeout(timer);
  }
  if (!res.ok) {
    const text = await res.text();
    let body: unknown = text;
    try {
      body = JSON.parse(text);
    } catch {
      /* raw text */
    }
    throw new ApiError(res.status, res.statusText, body);
  }
  if (res.status === 204) return undefined as T;
  const body = await res.json();
  return body as T;
}

export const api = {
  health: () => publicGet<{ status: string; version: string }>("/health"),

  me: () => request<MeResponse>("/api/v1/me"),

  createWorkspace: (name: string) =>
    request<{ id: string; name: string; created_at: string }>("/api/v1/workspaces", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),

  seed: () => request<SeedResponse>("/api/v1/internal/seed", { method: "POST" }),

  listMonitors: (workspaceId: string) =>
    request<Monitor[]>(`/api/v1/workspaces/${workspaceId}/monitors`),

  getMonitor: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}`),

  createMonitor: (workspaceId: string, body: MonitorCreateInput) =>
    request<Monitor>(`/api/v1/workspaces/${workspaceId}/monitors`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  discoverSitemap: (workspaceId: string, url: string, maxUrls?: number) =>
    request<SitemapDiscovery>(`/api/v1/workspaces/${workspaceId}/monitors/discover-sitemap`, {
      method: "POST",
      body: JSON.stringify({ url, max_urls: maxUrls ?? 200 }),
    }),

  createMonitorsFromSitemap: (
    workspaceId: string,
    body: {
      url: string;
      urls: string[];
      mode?: string;
      css_selector?: string | null;
      schedule_interval_minutes?: number;
      js_required?: boolean;
      ignore_selectors?: string[] | null;
      ignore_regexes?: string[] | null;
    },
  ) =>
    request<SitemapImportResult>(
      `/api/v1/workspaces/${workspaceId}/monitors/from-sitemap`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  updateMonitor: (workspaceId: string, monitorId: string, body: MonitorUpdateInput) =>
    request<Monitor>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  pauseMonitor: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/pause`, {
      method: "POST",
    }),

  resumeMonitor: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/resume`, {
      method: "POST",
    }),

  pauseAllMonitors: (workspaceId: string) =>
    request<{ updated: number }>(
      `/api/v1/workspaces/${workspaceId}/monitors/pause-all`,
      { method: "POST" },
    ),

  resumeAllMonitors: (workspaceId: string) =>
    request<{ updated: number }>(
      `/api/v1/workspaces/${workspaceId}/monitors/resume-all`,
      { method: "POST" },
    ),

  deleteMonitor: (workspaceId: string, monitorId: string) =>
    request<void>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}`, {
      method: "DELETE",
    }),

  runMonitor: (workspaceId: string, monitorId: string) =>
    request<{ run_id: string; status: string; message: string }>(
      `/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/run`,
      { method: "POST" },
    ),

  getRun: (workspaceId: string, runId: string) =>
    request<MonitorRunLog>(`/api/v1/workspaces/${workspaceId}/runs/${runId}`),

  getRunDetail: (workspaceId: string, runId: string) =>
    request<MonitorRunLog>(`/api/v1/workspaces/${workspaceId}/runs/${runId}`),

  listRunLogs: (workspaceId: string, opts?: RunLogFilters) => {
    const q = new URLSearchParams();
    if (opts?.monitorId) q.set("monitor_id", opts.monitorId);
    if (opts?.outcome && opts.outcome !== "all") q.set("outcome", opts.outcome);
    if (opts?.from) q.set("date_from", opts.from);
    if (opts?.to) q.set("date_to", opts.to);
    if (opts?.limit) q.set("limit", String(opts.limit));
    if (opts?.offset) q.set("offset", String(opts.offset));
    const qs = q.toString();
    return request<RunLogPage>(
      `/api/v1/workspaces/${workspaceId}/runs${qs ? `?${qs}` : ""}`,
    );
  },

  /** Authenticated run-log export blob (CSV or JSON), honouring the Logs filters. */
  exportRunLogs: (
    workspaceId: string,
    opts?: RunLogFilters,
    format: ExportFormat = "csv",
  ) => {
    const q = new URLSearchParams();
    q.set("format", format);
    if (opts?.monitorId) q.set("monitor_id", opts.monitorId);
    if (opts?.outcome && opts.outcome !== "all") q.set("outcome", opts.outcome);
    if (opts?.from) q.set("date_from", opts.from);
    if (opts?.to) q.set("date_to", opts.to);
    return requestBlob(
      `/api/v1/workspaces/${workspaceId}/export/runs?${q.toString()}`,
    );
  },

  /** Authenticated monitor export blob (CSV or JSON). */
  exportMonitors: (workspaceId: string, format: ExportFormat = "csv") =>
    requestBlob(
      `/api/v1/workspaces/${workspaceId}/export/monitors?format=${format}`,
    ),

  /** Authenticated change export blob (JSON). */
  exportChanges: (workspaceId: string) =>
    requestBlob(`/api/v1/workspaces/${workspaceId}/export/changes`),

  listRuns: (workspaceId: string, monitorId: string) =>
    request<MonitorRun[]>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/runs`),

  getSnapshot: (workspaceId: string, snapshotId: string) =>
    request<SnapshotAccess>(`/api/v1/workspaces/${workspaceId}/snapshots/${snapshotId}`),

  listChanges: (workspaceId: string, monitorId: string) =>
    request<ChangeEvent[]>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/changes`),

  getValueHistory: (workspaceId: string, monitorId: string) =>
    request<ValueHistory>(
      `/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/value-history`,
    ),

  getChange: (workspaceId: string, changeId: string) =>
    request<ChangeEventDetail>(`/api/v1/workspaces/${workspaceId}/changes/${changeId}`),

  askChangeAi: (workspaceId: string, changeId: string, prompt: string) =>
    request<{ text: string }>(
      `/api/v1/workspaces/${workspaceId}/changes/${changeId}/ask-ai`,
      {
        method: "POST",
        body: JSON.stringify({ prompt }),
      },
    ),

  listAlerts: (
    workspaceId: string,
    opts?: { unread_only?: boolean; include_noise?: boolean; limit?: number },
  ) => {
    const q = new URLSearchParams();
    if (opts?.unread_only) q.set("unread_only", "true");
    if (opts?.include_noise) q.set("include_noise", "true");
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return request<AlertInboxItem[]>(
      `/api/v1/workspaces/${workspaceId}/alerts${qs ? `?${qs}` : ""}`,
    );
  },

  alertsSummary: (workspaceId: string) =>
    request<AlertsSummary>(`/api/v1/workspaces/${workspaceId}/alerts/summary`),

  getChangeActivity: (workspaceId: string, opts?: { days?: number; include_noise?: boolean }) => {
    const q = new URLSearchParams();
    if (opts?.days) q.set("days", String(opts.days));
    if (opts?.include_noise) q.set("include_noise", "true");
    const qs = q.toString();
    return request<ChangeActivity>(
      `/api/v1/workspaces/${workspaceId}/changes/activity${qs ? `?${qs}` : ""}`,
    );
  },

  markChangeRead: (workspaceId: string, changeId: string, isRead = true) =>
    request<ChangeEvent>(`/api/v1/workspaces/${workspaceId}/changes/${changeId}/read`, {
      method: "POST",
      body: JSON.stringify({ is_read: isRead }),
    }),

  markAllAlertsRead: (workspaceId: string) =>
    request<AlertsSummary>(`/api/v1/workspaces/${workspaceId}/alerts/read-all`, {
      method: "POST",
    }),

  getUsage: (workspaceId: string) =>
    request<Usage>(`/api/v1/workspaces/${workspaceId}/usage`),

  listNotificationChannels: (workspaceId: string) =>
    request<NotificationChannel[]>(
      `/api/v1/workspaces/${workspaceId}/notification-channels`,
    ),

  getWorkspace: (workspaceId: string) =>
    request<{
      id: string;
      name: string;
      digest_cadence: string;
      digest_hour_utc: number;
      ai_summaries_enabled: boolean;
      plan?: string;
      plan_status?: string;
    }>(`/api/v1/workspaces/${workspaceId}`),

  updateWorkspace: (
    workspaceId: string,
    body: {
      name?: string;
      digest_cadence?: string;
      digest_hour_utc?: number;
      ai_summaries_enabled?: boolean;
    },
  ) =>
    request<{
      id: string;
      name: string;
      digest_cadence: string;
      digest_hour_utc: number;
      ai_summaries_enabled: boolean;
      plan?: string;
    }>(`/api/v1/workspaces/${workspaceId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  createNotificationChannel: (
    workspaceId: string,
    body: { type?: string; address: string; enabled?: boolean },
  ) =>
    request<NotificationChannel>(
      `/api/v1/workspaces/${workspaceId}/notification-channels`,
      {
        method: "POST",
        body: JSON.stringify({ type: "email", enabled: true, ...body }),
      },
    ),

  markChangeNoise: (workspaceId: string, changeId: string, isNoise: boolean) =>
    request<ChangeEvent>(`/api/v1/workspaces/${workspaceId}/changes/${changeId}/noise`, {
      method: "POST",
      body: JSON.stringify({ is_noise: isNoise }),
    }),

  updateNotificationChannel: (
    workspaceId: string,
    channelId: string,
    body: { address?: string; enabled?: boolean },
  ) =>
    request<NotificationChannel>(
      `/api/v1/workspaces/${workspaceId}/notification-channels/${channelId}`,
      {
        method: "PATCH",
        body: JSON.stringify(body),
      },
    ),

  deleteNotificationChannel: (workspaceId: string, channelId: string) =>
    request<void>(`/api/v1/workspaces/${workspaceId}/notification-channels/${channelId}`, {
      method: "DELETE",
    }),

  // Enterprise (Phase 6–7) — all go through the same authHeaders() so
  // Clerk JWT (or dev internal token) is attached consistently.
  bulkImportMonitors: (
    workspaceId: string,
    opts: { csvText?: string; jsonItems?: MonitorCreateInput[] },
  ) =>
    request<BulkImportResponse>(`/api/v1/workspaces/${workspaceId}/monitors/import`, {
      method: "POST",
      body: JSON.stringify({
        ...(opts.csvText !== undefined ? { csv_text: opts.csvText } : {}),
        ...(opts.jsonItems !== undefined ? { items: opts.jsonItems } : {}),
      }),
    }),

  listApiKeys: (workspaceId: string) =>
    request<ApiKeyRow[]>(`/api/v1/workspaces/${workspaceId}/api-keys`),

  createApiKey: (workspaceId: string, name: string, role: "viewer" | "member" | "admin" = "viewer") =>
    request<ApiKeyCreated>(`/api/v1/workspaces/${workspaceId}/api-keys`, {
      method: "POST",
      body: JSON.stringify({ name, role }),
    }),

  deleteApiKey: (workspaceId: string, keyId: string) =>
    request<void>(`/api/v1/workspaces/${workspaceId}/api-keys/${keyId}`, {
      method: "DELETE",
    }),

  listWebhooks: (workspaceId: string) =>
    request<WebhookOut[]>(`/api/v1/workspaces/${workspaceId}/webhooks`),

  createWebhook: (workspaceId: string, url: string) =>
    request<WebhookOut>(`/api/v1/workspaces/${workspaceId}/webhooks`, {
      method: "POST",
      body: JSON.stringify({ url }),
    }),

  deleteWebhook: (workspaceId: string, endpointId: string) =>
    request<void>(`/api/v1/workspaces/${workspaceId}/webhooks/${endpointId}`, {
      method: "DELETE",
    }),

  listMembers: (workspaceId: string) =>
    request<WorkspaceMemberRow[]>(`/api/v1/workspaces/${workspaceId}/members`),

  updateMemberRole: (workspaceId: string, userId: string, role: string) =>
    request<WorkspaceMemberRow>(`/api/v1/workspaces/${workspaceId}/members/${userId}`, {
      method: "PATCH",
      body: JSON.stringify({ role }),
    }),

  removeMember: (workspaceId: string, userId: string) =>
    request<void>(`/api/v1/workspaces/${workspaceId}/members/${userId}`, {
      method: "DELETE",
    }),

  listAuditLogs: (workspaceId: string, opts?: { limit?: number }) => {
    const q = new URLSearchParams();
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return request<AuditLogRow[]>(
      `/api/v1/workspaces/${workspaceId}/audit-logs${qs ? `?${qs}` : ""}`,
    );
  },

  testNotificationChannel: (workspaceId: string, channelId: string) =>
    request<{ ok: boolean; detail: string }>(
      `/api/v1/workspaces/${workspaceId}/notification-channels/${channelId}/test`,
      { method: "POST" },
    ),

  listWebhookDeliveries: (
    workspaceId: string,
    opts?: { limit?: number },
  ) => {
    const q = new URLSearchParams();
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return request<WebhookDelivery[]>(
      `/api/v1/workspaces/${workspaceId}/webhook-deliveries${qs ? `?${qs}` : ""}`,
    );
  },

  retryWebhookDelivery: (workspaceId: string, deliveryId: string) =>
    request<{ id: string; status: string; retried: boolean; message: string }>(
      `/api/v1/workspaces/${workspaceId}/webhook-deliveries/${deliveryId}/retry`,
      { method: "POST" },
    ),

  // --- webdog.ai parity: brand-aware dashboard ---
  brandInfo: (workspaceId: string, url: string, opts?: { signal?: AbortSignal }) =>
    request<BrandInfo>(`/api/v1/workspaces/${workspaceId}/monitors/brand-info`, {
      method: "POST",
      body: JSON.stringify({ url }),
      signal: opts?.signal,
    }),

  enrichBrand: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/brand`, {
      method: "POST",
    }),

  /** Queue a fresh live screenshot of the page; poll the monitor for `brand.preview_at`. */
  refreshLivePreview: (workspaceId: string, monitorId: string) =>
    request<{ queued: boolean }>(
      `/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/brand/preview`,
      { method: "POST" },
    ),

  selectorPreview: (workspaceId: string, url: string, jsRequired?: boolean) =>
    request<SelectorPreview>(`/api/v1/workspaces/${workspaceId}/monitors/selector-preview`, {
      method: "POST",
      body: JSON.stringify(jsRequired ? { url, js_required: true } : { url }),
    }),

  // --- webdog.ai parity: per-account (bring-your-own) keys ---
  getWorkspaceSettings: (workspaceId: string) =>
    request<WorkspaceSettings>(`/api/v1/workspaces/${workspaceId}/settings`),

  getModelCatalog: () => request<ModelCatalog>("/api/v1/model-catalog"),

  updateWorkspaceKeys: (
    workspaceId: string,
    body: {
      llm_api_key?: string;
      llm_api_base?: string;
      llm_model?: string;
      resend_api_key?: string;
      email_from?: string;
    },
  ) =>
    request<WorkspaceSettings>(`/api/v1/workspaces/${workspaceId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  // --- webdog.ai parity: public share links ---
  createShareLink: (workspaceId: string, monitorId: string, expiresDays?: number) =>
    request<ShareLinkCreated>(
      `/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/share-links`,
      {
        method: "POST",
        body: JSON.stringify({ expires_days: expiresDays ?? null }),
      },
    ),

  listShareLinks: (workspaceId: string, monitorId: string) =>
    request<ShareLinkRow[]>(
      `/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/share-links`,
    ),

  revokeShareLink: (workspaceId: string, monitorId: string, linkId: string) =>
    request<void>(
      `/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/share-links/${linkId}`,
      { method: "DELETE" },
    ),

  getPublicShare: (token: string) =>
    publicGet<PublicShare>(`/api/v1/public/share/${encodeURIComponent(token)}`),

  // --- webdog.ai parity: team invite links ---
  createInvite: (
    workspaceId: string,
    body: { role: string; max_uses: number; expires_days: number | null },
  ) =>
    request<InviteCreated>(`/api/v1/workspaces/${workspaceId}/invites`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  listInvites: (workspaceId: string) =>
    request<InviteRow[]>(`/api/v1/workspaces/${workspaceId}/invites`),

  revokeInvite: (workspaceId: string, inviteId: string) =>
    request<void>(`/api/v1/workspaces/${workspaceId}/invites/${inviteId}`, {
      method: "DELETE",
    }),

  previewInvite: (token: string) =>
    publicGet<InvitePreview>(`/api/v1/invites/${encodeURIComponent(token)}/preview`),

  redeemInvite: (token: string) =>
    request<InviteRedeem>(`/api/v1/invites/${encodeURIComponent(token)}/redeem`, {
      method: "POST",
    }),

  bulkAction: (workspaceId: string, body: { monitor_ids: string[]; action: string }) =>
    request<{ updated?: number; deleted?: number; missing: string[] }>(
      `/api/v1/workspaces/${workspaceId}/monitors/bulk`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  badgeUrl: (workspaceId: string, monitorId: string) =>
    `${config.apiBaseUrl}/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/badge.svg`,

  // SSE via fetch streaming (EventSource can't send an Authorization header).
  //
  // Parsing follows the SSE wire format instead of assuming `\n\n` framing with
  // a single-line data field: CRLF/CR line endings, comment frames and
  // multi-line data are all handled. The server emits `: beat` heartbeats to
  // stop proxies reaping an idle stream; those must be dropped rather than
  // dispatched as a bogus "message" event.
  streamMonitorEvents: async (
    workspaceId: string,
    monitorId: string,
    onEvent: (event: string, data: unknown) => void,
    signal?: AbortSignal,
  ) => {
    const headers = await authHeaders();
    const res = await fetch(
      `${config.apiBaseUrl}/api/v1/workspaces/${workspaceId}/monitors/${monitorId}/events`,
      { headers: { ...headers, Accept: "text/event-stream" }, signal, cache: "no-store" },
    );
    if (!res.ok || !res.body) throw new ApiError(res.status, "SSE failed", null);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    const dispatch = (frame: string) => {
      let event = "message";
      const dataLines: string[] = [];
      for (const line of frame.split("\n")) {
        if (line === "" || line.startsWith(":")) continue; // blank or comment
        const colon = line.indexOf(":");
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? "" : line.slice(colon + 1);
        if (value.startsWith(" ")) value = value.slice(1); // strip one leading space
        if (field === "event") event = value || "message";
        else if (field === "data") dataLines.push(value);
      }
      if (dataLines.length === 0) return; // heartbeat-only frame
      const raw = dataLines.join("\n");
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        parsed = raw;
      }
      // Dispatch outside the parse try/catch: otherwise an exception thrown by
      // the callback would be swallowed and the event re-delivered as a string.
      onEvent(event, parsed);
    };

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          buffer += decoder.decode().replace(/\r/g, "");
          if (buffer.trim() !== "") dispatch(buffer);
          break;
        }
        // Drop CR outright: it is only ever a line terminator here (JSON escapes
        // it as \\r), and removing it avoids a false frame boundary when a CRLF
        // pair is split across two chunks.
        buffer += decoder.decode(value, { stream: true }).replace(/\r/g, "");
        const parts = buffer.split("\n\n");
        buffer = parts.pop() ?? "";
        for (const part of parts) {
          if (part.trim() !== "") dispatch(part);
        }
      }
    } finally {
      reader.releaseLock();
    }
  },
};
