import { api } from "@/lib/api";
import { getClerkUserId, setClerkUserId } from "@/lib/auth-token";
import { config } from "@/lib/config";
import { clearQueryCache, fetchCached, readCache, writeCache } from "@/lib/query-cache";

const STORAGE_KEY = "web_observer_workspace_id";
const LEGACY_STORAGE_KEY = "mtw_workspace_id";

function migrateWorkspaceKey() {
  if (typeof window === "undefined") return;
  const legacy = localStorage.getItem(LEGACY_STORAGE_KEY);
  if (legacy && !localStorage.getItem(STORAGE_KEY)) {
    localStorage.setItem(STORAGE_KEY, legacy);
  }
}

export function getStoredWorkspaceId(): string | null {
  if (typeof window === "undefined") return null;
  migrateWorkspaceKey();
  const stored = localStorage.getItem(STORAGE_KEY);
  if (stored) return stored;
  // Only use the seeded dev workspace id when Clerk is off.
  if (!config.clerkEnabled && config.devWorkspaceId) {
    return config.devWorkspaceId;
  }
  return null;
}

export function setStoredWorkspaceId(id: string) {
  localStorage.setItem(STORAGE_KEY, id);
  localStorage.removeItem(LEGACY_STORAGE_KEY);
}

/**
 * Resolve the active workspace:
 * - Clerk mode: GET /me (auto-provisions default workspace)
 * - Dev mode: seed internal workspace if needed
 *
 * Concurrent callers within the same tick share the in-flight promise so we
 * don't fire N redundant /me (or seed) requests on a single page mount.
 * Call `invalidateWorkspace()` to force a re-resolution.
 *
 * The cache is keyed by the current Clerk user id: if the user changes (or
 * signs out) between calls, the cached promise and the stored workspace id are
 * discarded so user B can never see user A's workspace.
 */
let workspacePromise: Promise<string> | null = null;
let workspacePromiseUid: string | null = null;
let resolutionGeneration = 0;

function _resetInMemoryWorkspace(): void {
  resolutionGeneration += 1;
  setClerkUserId(null);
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
  const uid = config.clerkEnabled ? getClerkUserId() : null;
  _resetInMemoryWorkspace();
  if (uid) {
    setClerkUserId(uid);
    workspacePromiseUid = uid;
  }
  setStoredWorkspaceId(id);
  writeCache("activeWorkspaceId", id);
  writeCache("activeWorkspaceUid", uid);
  workspacePromise = Promise.resolve(id);
}

export function invalidateWorkspace(): void {
  // Drop the tracked identity and query cache too: a stale Clerk user id or
  // cached workspace data would make the next ensureWorkspace() or page load
  // treat a fresh sign-in / workspace switch as a cache hit for the old user.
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
      writeCache("activeWorkspaceId", e.newValue);
      workspacePromise = Promise.resolve(e.newValue);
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
  // Drop any cache that belongs to a different (or now signed-out) user before
  // trusting it. This is the safety net when Clerk's user changes without an
  // explicit invalidateWorkspace() call.
  if (config.clerkEnabled) {
    const uid = getClerkUserId();
    if (workspacePromise && workspacePromiseUid !== uid) {
      invalidateWorkspace();
      // The previously stored workspace id belonged to the other user; don't
      // reuse it as a "preferred" id for the new user.
      if (typeof window !== "undefined") localStorage.removeItem(STORAGE_KEY);
    }
  }

  if (workspacePromise) return workspacePromise;

  const requestUid = config.clerkEnabled ? getClerkUserId() : null;
  const myGeneration = resolutionGeneration;
  const isCurrent = () => myGeneration === resolutionGeneration;
  workspacePromiseUid = requestUid;

  let currentPromise: Promise<string> | null = null;
  currentPromise = (async () => {
    if (config.clerkEnabled) {
      const me = await getCachedMe();
      if (!isCurrent()) {
        // Stale resolution after invalidateWorkspace(); do not republish
        // identity, stored workspace id, or cache state.
        if (me.workspaces[0]?.id) return me.workspaces[0].id;
        if (workspacePromise && workspacePromise !== currentPromise) {
          return workspacePromise;
        }
        throw new Error("Workspace resolution stale or unavailable");
      }
      // Keep the tracked user id in sync with the authenticated identity and
      // re-tag the cache so a subsequent user switch is detected.
      setClerkUserId(me.clerk_user_id);
      workspacePromiseUid = me.clerk_user_id;
      if (me.workspaces.length > 0) {
        // Prefer a previously chosen id only if the user is still a member.
        // Never use NEXT_PUBLIC_DEV_WORKSPACE_ID here — that is the internal seed workspace.
        const preferred = localStorage.getItem(STORAGE_KEY);
        const match = preferred
          ? me.workspaces.find((w) => w.id === preferred)
          : undefined;
        const id = match?.id ?? me.workspaces[0].id;
        setStoredWorkspaceId(id);
        writeCache("activeWorkspaceId", id);
        writeCache("activeWorkspaceUid", me.clerk_user_id ?? null);
        return id;
      }
      const created = await api.createWorkspace("My workspace");
      if (!isCurrent()) return created.id;
      setStoredWorkspaceId(created.id);
      writeCache("activeWorkspaceId", created.id);
      writeCache("activeWorkspaceUid", me.clerk_user_id ?? null);
      return created.id;
    }

    const existing = getStoredWorkspaceId();
    if (existing) {
      // Validate still accessible
      try {
        await api.getUsage(existing);
        if (!isCurrent()) return existing;
        writeCache("activeWorkspaceId", existing);
        writeCache("activeWorkspaceUid", null);
        return existing;
      } catch {
        // fall through to seed
      }
    }

    const seed = await api.seed();
    if (!isCurrent()) return seed.workspace_id;
    setStoredWorkspaceId(seed.workspace_id);
    writeCache("activeWorkspaceId", seed.workspace_id);
    writeCache("activeWorkspaceUid", null);
    return seed.workspace_id;
  })().catch((err) => {
    // Don't cache failures — but never clear a newer resolution's promise.
    if (isCurrent() && workspacePromise === currentPromise) {
      workspacePromise = null;
      workspacePromiseUid = null;
    }
    throw err;
  });

  workspacePromise = currentPromise;
  return workspacePromise;
}
