import { api, isGithubOAuthEnabled } from "@/lib/api";
import { getCurrentUserId, setCurrentUserId } from "@/lib/auth-token";
import { config } from "@/lib/config";
import { clearQueryCache, fetchCached, readCache, writeCache } from "@/lib/query-cache";

const STORAGE_KEY = "web_observer_workspace_id";
const LEGACY_STORAGE_KEY = "mtw_workspace_id";

function migrateWorkspaceKey() {
  if (typeof window === "undefined") return;
  try {
    const legacy = localStorage.getItem(LEGACY_STORAGE_KEY);
    if (legacy && !localStorage.getItem(STORAGE_KEY)) {
      localStorage.setItem(STORAGE_KEY, legacy);
    }
  } catch {}
}

export function getStoredWorkspaceId(): string | null {
  if (typeof window === "undefined") return null;
  migrateWorkspaceKey();
  let stored: string | null = null;
  try {
    stored = localStorage.getItem(STORAGE_KEY);
  } catch {}
  if (stored) return stored;
  if (config.devModeEnabled && config.devWorkspaceId) {
    return config.devWorkspaceId;
  }
  return null;
}

export function setStoredWorkspaceId(id: string) {
  if (typeof window === "undefined") return;
  try {
    localStorage.setItem(STORAGE_KEY, id);
    localStorage.removeItem(LEGACY_STORAGE_KEY);
  } catch {}
}

/**
 * Resolve the active workspace:
 * - Session mode (GitHub OAuth / prod): GET /me (default workspace provisioned at login)
 * - Dev internal-token mode (when GitHub OAuth is not configured): seed internal workspace if needed
 *
 * Concurrent callers within the same tick share the in-flight promise so we
 * don't fire N redundant /me (or seed) requests on a single page mount.
 * Call `invalidateWorkspace()` to force a re-resolution.
 *
 * The cache is keyed by the current user id: if the user changes (or signs
 * out) between calls, the cached promise and stored workspace id are discarded
 * so user B can never see user A's workspace.
 */
let workspacePromise: Promise<string> | null = null;
let workspacePromiseUid: string | null = null;
let resolutionGeneration = 0;

function _resetInMemoryWorkspace(): void {
  resolutionGeneration += 1;
  setCurrentUserId(null);
  clearQueryCache();
  workspacePromise = null;
  workspacePromiseUid = null;
}

/**
 * Atomically switch the active workspace in-memory and in localStorage so
 * subsequent client-side navigations resolve the new workspace immediately
 * without triggering cross-tab removal events.
 */
export function switchWorkspace(id: string): void {
  const uid = getCurrentUserId();
  _resetInMemoryWorkspace();
  if (uid) {
    setCurrentUserId(uid);
    workspacePromiseUid = uid;
  }
  setStoredWorkspaceId(id);
  writeCache("activeWorkspaceId", id);
  writeCache("activeWorkspaceUid", uid);
  workspacePromise = Promise.resolve(id);
}

export function invalidateWorkspace(): void {
  _resetInMemoryWorkspace();
  if (typeof window !== "undefined") {
    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch {}
  }
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (e) => {
    if (e.key !== STORAGE_KEY) return;
    if (e.newValue === null) {
      invalidateWorkspace();
      return;
    }
    const current = readCache<string>("activeWorkspaceId")?.data ?? null;
    if (e.newValue !== current) {
      _resetInMemoryWorkspace();
    }
  });
}

export function getCachedMe(options?: { force?: boolean; maxAgeMs?: number }) {
  return fetchCached("me", () => api.me(), {
    force: options?.force,
    maxAgeMs: options?.maxAgeMs ?? 30_000,
  });
}

export async function ensureWorkspace(): Promise<string> {
  const uid = getCurrentUserId();
  if (workspacePromise && workspacePromiseUid !== uid) {
    invalidateWorkspace();
  }

  if (workspacePromise) return workspacePromise;

  const requestUid = getCurrentUserId();
  const myGeneration = resolutionGeneration;
  const isCurrent = () => myGeneration === resolutionGeneration;
  workspacePromiseUid = requestUid;

  let currentPromise: Promise<string> | null = null;
  const adoptNewerOrThrow = (): Promise<string> => {
    if (workspacePromise && workspacePromise !== currentPromise) {
      return workspacePromise;
    }
    throw new Error("Workspace resolution stale or unavailable");
  };

  currentPromise = (async () => {
    const useSessionAuth = !config.devModeEnabled || (await isGithubOAuthEnabled());

    if (useSessionAuth) {
      const me = await getCachedMe();
      if (!isCurrent()) return adoptNewerOrThrow();
      const identity = me.github_user_id ?? me.id ?? null;
      setCurrentUserId(identity);
      workspacePromiseUid = identity;
      if (me.workspaces.length > 0) {
        let preferred: string | null = null;
        if (typeof window !== "undefined") {
          try {
            preferred = localStorage.getItem(STORAGE_KEY);
          } catch {}
        }
        const match = preferred
          ? me.workspaces.find((w) => w.id === preferred)
          : undefined;
        const id = match?.id ?? me.workspaces[0].id;
        setStoredWorkspaceId(id);
        writeCache("activeWorkspaceId", id);
        writeCache("activeWorkspaceUid", identity);
        return id;
      }
      const created = await api.createWorkspace("My workspace");
      if (!isCurrent()) return adoptNewerOrThrow();
      setStoredWorkspaceId(created.id);
      writeCache("activeWorkspaceId", created.id);
      writeCache("activeWorkspaceUid", identity);
      return created.id;
    }

    const existing = getStoredWorkspaceId();
    if (existing) {
      try {
        await api.getUsage(existing);
        if (!isCurrent()) return adoptNewerOrThrow();
        writeCache("activeWorkspaceId", existing);
        writeCache("activeWorkspaceUid", null);
        return existing;
      } catch {
        // fall through to seed
      }
    }

    const seed = await api.seed();
    if (!isCurrent()) return adoptNewerOrThrow();
    setStoredWorkspaceId(seed.workspace_id);
    writeCache("activeWorkspaceId", seed.workspace_id);
    writeCache("activeWorkspaceUid", null);
    return seed.workspace_id;
  })().catch((err) => {
    if (isCurrent() && workspacePromise === currentPromise) {
      workspacePromise = null;
      workspacePromiseUid = null;
    }
    throw err;
  });

  workspacePromise = currentPromise;
  return workspacePromise;
}
