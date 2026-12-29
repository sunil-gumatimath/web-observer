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
  github_user_id: string | null;
  github_login: string | null;
  avatar_url: string | null;
  is_internal: boolean;
  workspaces: Array<{ id: string; name: string; created_at: string }>;
};

export type AuthStatusResponse = {
  github_oauth_enabled: boolean;
};

let authStatusCache: { value: boolean; fetchedAt: number } | null = null;
let authStatusPromise: Promise<boolean> | null = null;
const AUTH_STATUS_TTL_MS = 15_000;

export function resetAuthStatusCache(): void {
  authStatusCache = null;
  authStatusPromise = null;
}

export async function isGithubOAuthEnabled(): Promise<boolean> {
  if (!config.devModeEnabled) return true;
  if (authStatusCache && Date.now() - authStatusCache.fetchedAt < AUTH_STATUS_TTL_MS) {
    return authStatusCache.value;
  }
  if (!authStatusPromise) {
    authStatusPromise = fetch(`${config.apiBaseUrl}/api/v1/auth/status`, {
      cache: "no-store",
      credentials: "include",
    })
      .then(async (res) => {
        if (!res.ok) return true;
        const data = (await res.json()) as AuthStatusResponse;
        const enabled = Boolean(data.github_oauth_enabled);
        authStatusCache = { value: enabled, fetchedAt: Date.now() };
        return enabled;
      })
      .catch(() => true)
      .finally(() => {
        authStatusPromise = null;
      });
  }
  return authStatusPromise;
}

async function authHeaders(): Promise<Record<string, string>> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };

  // Production always relies on the HttpOnly session cookie (credentials: "include").
  // In dev mode, fall back to X-Internal-Token only when GitHub OAuth is not configured.
  if (config.devModeEnabled && config.internalToken) {
    const githubEnabled = await isGithubOAuthEnabled();
    if (!githubEnabled) {
      headers["X-Internal-Token"] = config.internalToken;
    }
  }

  return headers;
}

const FETCH_TIMEOUT_MS = 30_000;

type UnauthorizedListener = () => void;
const unauthorizedListeners = new Set<UnauthorizedListener>();

/**
 * Subscribe to 401 responses from authenticated requests (revoked or expired
 * session). Returns an unsubscribe function.
 */
export function onUnauthorized(listener: UnauthorizedListener): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

async function fetchCore<T>(
  path: string,
  opts?: {
    init?: RequestInit;
    authenticated?: boolean;
    includeCredentials?: boolean;
    asBlob?: boolean;
  },
): Promise<T> {
  const { init, authenticated = true, includeCredentials, asBlob = false } = opts ?? {};
  const headers = authenticated ? await authHeaders() : undefined;
  let mergedHeaders: Record<string, string> | undefined = headers ? { ...headers } : undefined;
  if (init?.headers) {
    const target: Record<string, string> = mergedHeaders ?? {};
    const entries: Array<[string, string]> =
      init.headers instanceof Headers
        ? Array.from(init.headers.entries())
        : Array.isArray(init.headers)
          ? init.headers
          : Object.entries(init.headers).filter(
              (entry): entry is [string, string] => entry[1] !== undefined,
            );
    for (const [key, value] of entries) {
      const lower = key.toLowerCase();
      for (const existing of Object.keys(target)) {
        if (existing.toLowerCase() === lower && existing !== key) {
          delete target[existing];
        }
      }
      target[key] = value;
    }
    mergedHeaders = target;
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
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
  let body: unknown = null;
  let blobResult: Blob | null = null;
  try {
    res = await fetch(`${config.apiBaseUrl}${path}`, {
      ...init,
      credentials: (includeCredentials ?? authenticated) ? "include" : "omit",
      signal: controller.signal,
      ...(mergedHeaders ? { headers: mergedHeaders } : {}),
      cache: "no-store",
    });

    if (res.status === 204) {
      return undefined as T;
    }

    if (res.ok && asBlob) {
      blobResult = await res.blob();
    } else {
      const text = await res.text();
      body = authenticated && !asBlob ? null : text;
      if (text) {
        try {
          body = JSON.parse(text);
        } catch {
          body = text;
        }
      }
    }
  } catch (err) {
    if (authenticated && err instanceof Error && err.name === "AbortError") {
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

  if (blobResult !== null) {
    return blobResult as T;
  }

  if (!res.ok) {
    if (res.status === 401 && authenticated) {
      for (const listener of unauthorizedListeners) listener();
    }
    const rawDetail =
      typeof body === "object" && body && "detail" in body
        ? (body as { detail: unknown }).detail
        : undefined;
    const message =
      authenticated && rawDetail !== undefined
        ? typeof rawDetail === "string"
          ? rawDetail
          : JSON.stringify(rawDetail)
        : res.statusText;
    throw new ApiError(res.status, message, body);
  }

  return body as T;
}

const request = <T>(path: string, init?: RequestInit): Promise<T> =>
  fetchCore<T>(path, { init, authenticated: true });

/** Authenticated binary fetch for exports (passes bearer / internal token). */
const requestBlob = (path: string): Promise<Blob> =>
  fetchCore<Blob>(path, { authenticated: true, asBlob: true });

const enc = encodeURIComponent;

const encodePathSegments = (path: string) =>
  path.split("/").map((seg) => encodeURIComponent(seg)).join("/");

/**
 * Brand/logo asset URL for re-hosted monitor images (served via the public
 * brand-asset endpoint so they render on the dashboard and public share pages).
 */
export function brandAssetUrl(path: string | null | undefined): string | null {
  if (!path || /[\u0000-\u001F\u007F]/.test(path)) return null;
  if (path.startsWith("http://") || path.startsWith("https://")) {
    return path;
  }
  if (path.startsWith("//") || path.startsWith("/\\") || path.startsWith("\\")) {
    return null;
  }
  if (path.startsWith("/")) {
    return `${config.apiBaseUrl}${path}`;
  }
  return `${config.apiBaseUrl}/api/v1/public/assets/${encodePathSegments(path)}`;
}

/**
 * Screenshot object URL. Uses NEXT_PUBLIC_SCREENSHOT_CDN_URL when configured,
 * otherwise falls back to signedUrl or the regular public-assets proxy.
 */
export function screenshotUrl(
  path: string | null | undefined,
  signedUrl?: string | null,
): string | null {
  const base = (process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL || "").replace(/\/+$/, "");
  if (base && path) {
    if (path.startsWith("http://") || path.startsWith("https://")) return path;
    if (!path.startsWith("/")) {
      return `${base}/${encodePathSegments(path)}`;
    }
  }
  if (signedUrl) return brandAssetUrl(signedUrl);
  return brandAssetUrl(path);
}

/** GET helper for endpoints that must NOT attach API auth (public share/invite). */
const publicGet = <T>(path: string): Promise<T> =>
  fetchCore<T>(path, { authenticated: false });

type WorkspaceInfo = {
  id: string;
  name: string;
  digest_cadence: string;
  digest_hour_utc: number;
  ai_summaries_enabled: boolean;
  plan?: string;
  plan_status?: string;
};

function runLogQuery(opts?: RunLogFilters, format?: ExportFormat): string {
  const q = new URLSearchParams();
  if (format) q.set("format", format);
  if (opts?.monitorId) q.set("monitor_id", opts.monitorId);
  if (opts?.outcome && opts.outcome !== "all") q.set("outcome", opts.outcome);
  if (opts?.from) q.set("date_from", opts.from);
  if (opts?.to) q.set("date_to", opts.to);
  if (!format) {
    if (opts?.limit) q.set("limit", String(opts.limit));
    if (opts?.offset) q.set("offset", String(opts.offset));
  }
  return q.toString();
}

export const api = {
  health: () => publicGet<{ status: string; version: string }>("/health"),

  logout: () =>
    fetchCore<{ status: string }>("/api/v1/auth/logout", {
      init: { method: "POST" },
      authenticated: false,
      includeCredentials: true,
    }),

  me: () => request<MeResponse>("/api/v1/me"),

  createWorkspace: (name: string) =>
    request<{ id: string; name: string; created_at: string }>("/api/v1/workspaces", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),

  seed: () => request<SeedResponse>("/api/v1/internal/seed", { method: "POST" }),

  listMonitors: (workspaceId: string) =>
    request<Monitor[]>(`/api/v1/workspaces/${enc(workspaceId)}/monitors`),

  getMonitor: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}`),

  createMonitor: (workspaceId: string, body: MonitorCreateInput) =>
    request<Monitor>(`/api/v1/workspaces/${enc(workspaceId)}/monitors`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  discoverSitemap: (workspaceId: string, url: string, maxUrls?: number) =>
    request<SitemapDiscovery>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/discover-sitemap`, {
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
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/from-sitemap`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  updateMonitor: (workspaceId: string, monitorId: string, body: MonitorUpdateInput) =>
    request<Monitor>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  pauseMonitor: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/pause`, {
      method: "POST",
    }),

  resumeMonitor: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/resume`, {
      method: "POST",
    }),

  pauseAllMonitors: (workspaceId: string) =>
    request<{ updated: number }>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/pause-all`,
      { method: "POST" },
    ),

  resumeAllMonitors: (workspaceId: string) =>
    request<{ updated: number }>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/resume-all`,
      { method: "POST" },
    ),

  deleteMonitor: (workspaceId: string, monitorId: string) =>
    request<void>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}`, {
      method: "DELETE",
    }),

  runMonitor: (workspaceId: string, monitorId: string) =>
    request<{ run_id: string; status: string; message: string }>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/run`,
      { method: "POST" },
    ),

  getRun: (workspaceId: string, runId: string) =>
    request<MonitorRunLog>(`/api/v1/workspaces/${enc(workspaceId)}/runs/${enc(runId)}`),

  listRunLogs: (workspaceId: string, opts?: RunLogFilters) => {
    const qs = runLogQuery(opts);
    return request<RunLogPage>(
      `/api/v1/workspaces/${enc(workspaceId)}/runs${qs ? `?${qs}` : ""}`,
    );
  },

  /** Authenticated run-log export blob (CSV or JSON), honouring the Logs filters. */
  exportRunLogs: (
    workspaceId: string,
    opts?: RunLogFilters,
    format: ExportFormat = "csv",
  ) =>
    requestBlob(
      `/api/v1/workspaces/${enc(workspaceId)}/export/runs?${runLogQuery(opts, format)}`,
    ),

  /** Authenticated monitor export blob (CSV or JSON). */
  exportMonitors: (workspaceId: string, format: ExportFormat = "csv") =>
    requestBlob(
      `/api/v1/workspaces/${enc(workspaceId)}/export/monitors?format=${enc(format)}`,
    ),

  /** Authenticated change export blob (JSON). */
  exportChanges: (workspaceId: string) =>
    requestBlob(`/api/v1/workspaces/${enc(workspaceId)}/export/changes`),

  listRuns: (workspaceId: string, monitorId: string) =>
    request<MonitorRun[]>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/runs`),

  getSnapshot: (workspaceId: string, snapshotId: string) =>
    request<SnapshotAccess>(`/api/v1/workspaces/${enc(workspaceId)}/snapshots/${enc(snapshotId)}`),

  listChanges: (workspaceId: string, monitorId: string) =>
    request<ChangeEvent[]>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/changes`),

  getValueHistory: (workspaceId: string, monitorId: string) =>
    request<ValueHistory>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/value-history`,
    ),

  getChange: (workspaceId: string, changeId: string) =>
    request<ChangeEventDetail>(`/api/v1/workspaces/${enc(workspaceId)}/changes/${enc(changeId)}`),

  askChangeAi: (workspaceId: string, changeId: string, prompt: string) =>
    request<{ text: string }>(
      `/api/v1/workspaces/${enc(workspaceId)}/changes/${enc(changeId)}/ask-ai`,
      {
        method: "POST",
        body: JSON.stringify({ prompt }),
      },
    ),

  listAlerts: (
    workspaceId: string,
    opts?: { unread_only?: boolean; include_noise?: boolean; noise_only?: boolean; limit?: number },
  ) => {
    const q = new URLSearchParams();
    if (opts?.unread_only) q.set("unread_only", "true");
    if (opts?.noise_only) q.set("noise_only", "true");
    if (opts?.include_noise) q.set("include_noise", "true");
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return request<AlertInboxItem[]>(
      `/api/v1/workspaces/${enc(workspaceId)}/alerts${qs ? `?${qs}` : ""}`,
    );
  },

  alertsSummary: (workspaceId: string) =>
    request<AlertsSummary>(`/api/v1/workspaces/${enc(workspaceId)}/alerts/summary`),

  getChangeActivity: (workspaceId: string, opts?: { days?: number; include_noise?: boolean }) => {
    const q = new URLSearchParams();
    if (opts?.days) q.set("days", String(opts.days));
    if (opts?.include_noise) q.set("include_noise", "true");
    const qs = q.toString();
    return request<ChangeActivity>(
      `/api/v1/workspaces/${enc(workspaceId)}/changes/activity${qs ? `?${qs}` : ""}`,
    );
  },

  markChangeRead: (workspaceId: string, changeId: string, isRead = true) =>
    request<ChangeEvent>(`/api/v1/workspaces/${enc(workspaceId)}/changes/${enc(changeId)}/read`, {
      method: "POST",
      body: JSON.stringify({ is_read: isRead }),
    }),

  markAllAlertsRead: (workspaceId: string) =>
    request<AlertsSummary>(`/api/v1/workspaces/${enc(workspaceId)}/alerts/read-all`, {
      method: "POST",
    }),

  getUsage: (workspaceId: string) =>
    request<Usage>(`/api/v1/workspaces/${enc(workspaceId)}/usage`),

  listNotificationChannels: (workspaceId: string) =>
    request<NotificationChannel[]>(
      `/api/v1/workspaces/${enc(workspaceId)}/notification-channels`,
    ),

  getWorkspace: (workspaceId: string) =>
    request<WorkspaceInfo>(`/api/v1/workspaces/${enc(workspaceId)}`),

  updateWorkspace: (
    workspaceId: string,
    body: {
      name?: string;
      digest_cadence?: string;
      digest_hour_utc?: number;
      ai_summaries_enabled?: boolean;
    },
  ) =>
    request<WorkspaceInfo>(`/api/v1/workspaces/${enc(workspaceId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  createNotificationChannel: (
    workspaceId: string,
    body: { type?: string; address: string; enabled?: boolean },
  ) =>
    request<NotificationChannel>(
      `/api/v1/workspaces/${enc(workspaceId)}/notification-channels`,
      {
        method: "POST",
        body: JSON.stringify({ type: "email", enabled: true, ...body }),
      },
    ),

  markChangeNoise: (workspaceId: string, changeId: string, isNoise: boolean) =>
    request<ChangeEvent>(`/api/v1/workspaces/${enc(workspaceId)}/changes/${enc(changeId)}/noise`, {
      method: "POST",
      body: JSON.stringify({ is_noise: isNoise }),
    }),

  updateNotificationChannel: (
    workspaceId: string,
    channelId: string,
    body: { address?: string; enabled?: boolean },
  ) =>
    request<NotificationChannel>(
      `/api/v1/workspaces/${enc(workspaceId)}/notification-channels/${enc(channelId)}`,
      {
        method: "PATCH",
        body: JSON.stringify(body),
      },
    ),

  deleteNotificationChannel: (workspaceId: string, channelId: string) =>
    request<void>(`/api/v1/workspaces/${enc(workspaceId)}/notification-channels/${enc(channelId)}`, {
      method: "DELETE",
    }),

  // Enterprise (Phase 6–7) — all go through the same authHeaders() / cookies
  // so session auth (or dev internal token) is attached consistently.
  bulkImportMonitors: (
    workspaceId: string,
    opts: { csvText?: string; jsonItems?: MonitorCreateInput[] },
  ) =>
    request<BulkImportResponse>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/import`, {
      method: "POST",
      body: JSON.stringify({
        ...(opts.csvText !== undefined ? { csv_text: opts.csvText } : {}),
        ...(opts.jsonItems !== undefined ? { items: opts.jsonItems } : {}),
      }),
    }),

  listApiKeys: (workspaceId: string) =>
    request<ApiKeyRow[]>(`/api/v1/workspaces/${enc(workspaceId)}/api-keys`),

  createApiKey: (workspaceId: string, name: string, role: "viewer" | "member" | "admin" = "viewer") =>
    request<ApiKeyCreated>(`/api/v1/workspaces/${enc(workspaceId)}/api-keys`, {
      method: "POST",
      body: JSON.stringify({ name, role }),
    }),

  deleteApiKey: (workspaceId: string, keyId: string) =>
    request<void>(`/api/v1/workspaces/${enc(workspaceId)}/api-keys/${enc(keyId)}`, {
      method: "DELETE",
    }),

  listWebhooks: (workspaceId: string) =>
    request<WebhookOut[]>(`/api/v1/workspaces/${enc(workspaceId)}/webhooks`),

  createWebhook: (workspaceId: string, url: string) =>
    request<WebhookOut>(`/api/v1/workspaces/${enc(workspaceId)}/webhooks`, {
      method: "POST",
      body: JSON.stringify({ url }),
    }),

  deleteWebhook: (workspaceId: string, endpointId: string) =>
    request<void>(`/api/v1/workspaces/${enc(workspaceId)}/webhooks/${enc(endpointId)}`, {
      method: "DELETE",
    }),

  listMembers: (workspaceId: string) =>
    request<WorkspaceMemberRow[]>(`/api/v1/workspaces/${enc(workspaceId)}/members`),

  updateMemberRole: (workspaceId: string, userId: string, role: string) =>
    request<WorkspaceMemberRow>(`/api/v1/workspaces/${enc(workspaceId)}/members/${enc(userId)}`, {
      method: "PATCH",
      body: JSON.stringify({ role }),
    }),

  removeMember: (workspaceId: string, userId: string) =>
    request<void>(`/api/v1/workspaces/${enc(workspaceId)}/members/${enc(userId)}`, {
      method: "DELETE",
    }),

  listAuditLogs: (workspaceId: string, opts?: { limit?: number }) => {
    const q = new URLSearchParams();
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return request<AuditLogRow[]>(
      `/api/v1/workspaces/${enc(workspaceId)}/audit-logs${qs ? `?${qs}` : ""}`,
    );
  },

  testNotificationChannel: (workspaceId: string, channelId: string) =>
    request<{ ok: boolean; detail: string }>(
      `/api/v1/workspaces/${enc(workspaceId)}/notification-channels/${enc(channelId)}/test`,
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
      `/api/v1/workspaces/${enc(workspaceId)}/webhook-deliveries${qs ? `?${qs}` : ""}`,
    );
  },

  retryWebhookDelivery: (workspaceId: string, deliveryId: string) =>
    request<{ id: string; status: string; retried: boolean; message: string }>(
      `/api/v1/workspaces/${enc(workspaceId)}/webhook-deliveries/${enc(deliveryId)}/retry`,
      { method: "POST" },
    ),

  // --- webdog.ai parity: brand-aware dashboard ---
  brandInfo: (workspaceId: string, url: string, opts?: { signal?: AbortSignal }) =>
    request<BrandInfo>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/brand-info`, {
      method: "POST",
      body: JSON.stringify({ url }),
      signal: opts?.signal,
    }),

  enrichBrand: (workspaceId: string, monitorId: string) =>
    request<Monitor>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/brand`, {
      method: "POST",
    }),

  /** Queue a fresh live screenshot of the page; poll the monitor for `brand.preview_at`. */
  refreshLivePreview: (workspaceId: string, monitorId: string) =>
    request<{ queued: boolean }>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/brand/preview`,
      { method: "POST" },
    ),

  selectorPreview: (workspaceId: string, url: string, jsRequired?: boolean) =>
    request<SelectorPreview>(`/api/v1/workspaces/${enc(workspaceId)}/monitors/selector-preview`, {
      method: "POST",
      body: JSON.stringify(jsRequired ? { url, js_required: true } : { url }),
    }),

  // --- webdog.ai parity: per-account (bring-your-own) keys ---
  getWorkspaceSettings: (workspaceId: string) =>
    request<WorkspaceSettings>(`/api/v1/workspaces/${enc(workspaceId)}/settings`),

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
    request<WorkspaceInfo>(`/api/v1/workspaces/${enc(workspaceId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  // --- webdog.ai parity: public share links ---
  createShareLink: (workspaceId: string, monitorId: string, expiresDays?: number) =>
    request<ShareLinkCreated>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/share-links`,
      {
        method: "POST",
        body: JSON.stringify({ expires_days: expiresDays ?? null }),
      },
    ),

  listShareLinks: (workspaceId: string, monitorId: string) =>
    request<ShareLinkRow[]>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/share-links`,
    ),

  revokeShareLink: (workspaceId: string, monitorId: string, linkId: string) =>
    request<void>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/share-links/${enc(linkId)}`,
      { method: "DELETE" },
    ),

  getPublicShare: (token: string) =>
    publicGet<PublicShare>(`/api/v1/public/share/${enc(token)}`),

  // --- webdog.ai parity: team invite links ---
  createInvite: (
    workspaceId: string,
    body: { role: string; max_uses: number; expires_days: number | null },
  ) =>
    request<InviteCreated>(`/api/v1/workspaces/${enc(workspaceId)}/invites`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  listInvites: (workspaceId: string) =>
    request<InviteRow[]>(`/api/v1/workspaces/${enc(workspaceId)}/invites`),

  revokeInvite: (workspaceId: string, inviteId: string) =>
    request<void>(`/api/v1/workspaces/${enc(workspaceId)}/invites/${enc(inviteId)}`, {
      method: "DELETE",
    }),

  previewInvite: (token: string) =>
    publicGet<InvitePreview>(`/api/v1/invites/${enc(token)}/preview`),

  redeemInvite: (token: string) =>
    request<InviteRedeem>(`/api/v1/invites/${enc(token)}/redeem`, {
      method: "POST",
    }),

  bulkAction: (workspaceId: string, body: { monitor_ids: string[]; action: string }) =>
    request<{ updated?: number; deleted?: number; missing: string[] }>(
      `/api/v1/workspaces/${enc(workspaceId)}/monitors/bulk`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  badgeUrl: (workspaceId: string, monitorId: string) =>
    `${config.apiBaseUrl}/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/badge.svg`,

  // SSE via fetch streaming (sends cookies and optional dev X-Internal-Token).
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
      `${config.apiBaseUrl}/api/v1/workspaces/${enc(workspaceId)}/monitors/${enc(monitorId)}/events`,
      {
        headers: { ...headers, Accept: "text/event-stream" },
        credentials: "include",
        signal,
        cache: "no-store",
      },
    );
    if (!res.ok || !res.body) {
      if (res.status === 401) {
        for (const listener of unauthorizedListeners) listener();
      }
      throw new ApiError(res.status, "SSE failed", null);
    }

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

    let finished = false;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          buffer += decoder.decode().replace(/\r/g, "");
          if (buffer.trim() !== "") dispatch(buffer);
          finished = true;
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
      if (!finished) {
        await reader.cancel().catch(() => {});
      }
      reader.releaseLock();
    }
  },
};
