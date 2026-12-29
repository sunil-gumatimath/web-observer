"use client";

import {
  createContext,
  Fragment,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { ToastProvider } from "@/components/toasts";
import {
  ApiError,
  api,
  isGithubOAuthEnabled,
  onUnauthorized,
  resetAuthStatusCache,
  type MeResponse,
} from "@/lib/api";
import { getCurrentUserId, setCurrentUserId } from "@/lib/auth-token";
import { config } from "@/lib/config";
import { readCache, writeCache } from "@/lib/query-cache";
import { getCachedMe, invalidateWorkspace } from "@/lib/workspace";

type SessionContextValue = {
  isLoaded: boolean;
  isSignedIn: boolean;
  githubOAuthEnabled: boolean;
  me: MeResponse | null;
  refresh: () => Promise<void>;
  signOut: () => Promise<void>;
  _generation?: number;
  _revoked?: boolean;
};

const SessionContext = createContext<SessionContextValue>({
  isLoaded: false,
  isSignedIn: false,
  githubOAuthEnabled: !config.devModeEnabled,
  me: null,
  refresh: async () => undefined,
  signOut: async () => undefined,
});

export function useSession(): SessionContextValue {
  return useContext(SessionContext);
}

/**
 * Resolves the active session from the backend `/api/v1/me` endpoint (backed
 * by the HttpOnly GitHub OAuth session cookie, or dev `X-Internal-Token` when
 * GitHub OAuth is not configured) and clears workspace caches on user switches
 * or sign-out.
 */
function SessionProvider({ children }: { children: ReactNode }) {
  const [isLoaded, setIsLoaded] = useState(false);
  const [githubOAuthEnabled, setGithubOAuthEnabled] = useState(!config.devModeEnabled);
  const [me, setMe] = useState<MeResponse | null>(null);
  const [sessionGeneration, setSessionGeneration] = useState(0);
  const [sessionRevoked, setSessionRevoked] = useState(false);
  const prevUserIdRef = useRef<string | null>(null);

  const clearSession = useCallback(() => {
    const hadUser = prevUserIdRef.current !== null || getCurrentUserId() !== null;
    prevUserIdRef.current = null;
    invalidateWorkspace();
    setCurrentUserId(null);
    setMe(null);
    setSessionRevoked(true);
    if (hadUser) {
      setSessionGeneration((g) => g + 1);
    }
  }, []);

  const loadSession = useCallback(async (force = false) => {
    const oauthEnabled = await isGithubOAuthEnabled();
    setGithubOAuthEnabled(oauthEnabled);

    // In dev mode without GitHub OAuth configured, don't gate public pages on /me.
    if (config.devModeEnabled && !oauthEnabled) {
      setMe(null);
      setIsLoaded(true);
      return;
    }

    try {
      const nextMe = await getCachedMe({ force });
      const nextUid = nextMe.github_user_id ?? nextMe.id ?? null;
      const tracked = getCurrentUserId();
      const switchedUser =
        (prevUserIdRef.current !== null && prevUserIdRef.current !== nextUid) ||
        (tracked !== null && nextUid !== null && tracked !== nextUid);
      prevUserIdRef.current = nextUid;
      if (switchedUser) {
        invalidateWorkspace();
        setCurrentUserId(nextUid);
        setSessionGeneration((g) => g + 1);
      } else {
        setCurrentUserId(nextUid);
      }
      setMe(nextMe);
      setSessionRevoked(false);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        clearSession();
      } else {
        prevUserIdRef.current = null;
        setMe(null);
      }
    } finally {
      setIsLoaded(true);
    }
  }, [clearSession]);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

  // A 401 from any later authenticated request means the session was revoked
  // or expired in another tab: drop the cached /me instead of showing stale UI.
  useEffect(() => onUnauthorized(clearSession), [clearSession]);

  const signOut = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      // Clear local state even if the API request fails.
    } finally {
      resetAuthStatusCache();
      prevUserIdRef.current = null;
      invalidateWorkspace();
      setCurrentUserId(null);
      setMe(null);
      setSessionRevoked(true);
      setSessionGeneration((g) => g + 1);
    }
  }, []);

  const isSignedIn = Boolean(me && !me.is_internal);

  const refresh = useCallback(() => loadSession(true), [loadSession]);

  return (
    <SessionContext.Provider
      value={{
        isLoaded,
        isSignedIn,
        githubOAuthEnabled,
        me,
        refresh,
        signOut,
        _generation: sessionGeneration,
        _revoked: sessionRevoked,
      }}
    >
      <Fragment key={sessionGeneration}>{children}</Fragment>
    </SessionContext.Provider>
  );
}

/**
 * Seeds the client session context and query cache with the `MeResponse`
 * already fetched on the server by `getServerSession()`, eliminating the
 * duplicate `/api/v1/me` round-trip and blocking spinner on initial load.
 */
export function AppSessionHydrator({
  initialMe,
  children,
}: {
  initialMe: MeResponse | null;
  children: ReactNode;
}) {
  const parent = useContext(SessionContext);
  const parentGen = parent._generation ?? 0;
  const [initialGen] = useState(parentGen);

  // Seed client-only cache synchronously once before child effects run.
  // Never mutate module-level query-cache on the server (shared across requests).
  // Never re-seed after a client-side 401 or sign-out, because bumping
  // sessionGeneration remounts this component with the original SSR initialMe.
  useState(() => {
    if (
      typeof window === "undefined" ||
      parent._revoked ||
      !initialMe ||
      initialMe.is_internal
    ) {
      return false;
    }
    const uid = initialMe.github_user_id ?? initialMe.id ?? null;
    const cached = readCache<MeResponse>("me");
    const cachedUid = cached ? (cached.data.github_user_id ?? cached.data.id ?? null) : null;
    // A cached /me from another account must not win over the server's view.
    // On re-run in Strict Mode, cachedUid already equals uid so this is idempotent.
    if (cached && cachedUid !== uid) {
      invalidateWorkspace();
    }
    if (!cached || cachedUid !== uid) {
      writeCache("me", initialMe);
    }
    if (uid) {
      setCurrentUserId(uid);
    }
    return true;
  });

  const useHydrated =
    !parent._revoked &&
    Boolean(initialMe && !initialMe.is_internal) &&
    parentGen === initialGen &&
    !parent.me;

  const value = useMemo<SessionContextValue>(() => {
    if (!useHydrated || !initialMe) return parent;
    return {
      ...parent,
      isLoaded: true,
      isSignedIn: true,
      githubOAuthEnabled: true,
      me: initialMe,
    };
  }, [useHydrated, initialMe, parent]);

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function Providers({ children }: { children: ReactNode }) {
  return (
    <ToastProvider>
      <SessionProvider>{children}</SessionProvider>
    </ToastProvider>
  );
}
