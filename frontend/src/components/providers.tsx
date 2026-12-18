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
  const prevUserIdRef = useRef<string | null>(null);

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
    } catch (err) {
      const hadUser = prevUserIdRef.current !== null || getCurrentUserId() !== null;
      prevUserIdRef.current = null;
      if (err instanceof ApiError && err.status === 401) {
        invalidateWorkspace();
        setCurrentUserId(null);
        setMe(null);
        if (hadUser) {
          setSessionGeneration((g) => g + 1);
        }
      } else {
        setMe(null);
      }
    } finally {
      setIsLoaded(true);
    }
  }, []);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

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
  useState(() => {
    if (typeof window === "undefined" || !initialMe || initialMe.is_internal) return false;
    if (!readCache<MeResponse>("me")) {
      writeCache("me", initialMe);
    }
    const uid = initialMe.github_user_id ?? initialMe.id ?? null;
    if (uid && !getCurrentUserId()) {
      setCurrentUserId(uid);
    }
    return true;
  });

  const useHydrated =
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
