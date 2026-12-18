"use client";

import {
  createContext,
  Fragment,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { ToastProvider } from "@/components/toasts";
import {
  api,
  ApiError,
  isGithubOAuthEnabled,
  resetAuthStatusCache,
  type MeResponse,
} from "@/lib/api";
import { getCurrentUserId, setCurrentUserId } from "@/lib/auth-token";
import { config } from "@/lib/config";
import { invalidateWorkspace } from "@/lib/workspace";

type SessionContextValue = {
  isLoaded: boolean;
  isSignedIn: boolean;
  githubOAuthEnabled: boolean;
  me: MeResponse | null;
  refresh: () => Promise<void>;
  signOut: () => Promise<void>;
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

  const loadSession = useCallback(async () => {
    const oauthEnabled = await isGithubOAuthEnabled();
    setGithubOAuthEnabled(oauthEnabled);

    // In dev mode without GitHub OAuth configured, don't gate public pages on /me.
    if (config.devModeEnabled && !oauthEnabled) {
      setMe(null);
      setIsLoaded(true);
      return;
    }

    try {
      const nextMe = await api.me();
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

  return (
    <SessionContext.Provider
      value={{
        isLoaded,
        isSignedIn,
        githubOAuthEnabled,
        me,
        refresh: loadSession,
        signOut,
      }}
    >
      <Fragment key={sessionGeneration}>{children}</Fragment>
    </SessionContext.Provider>
  );
}

export function Providers({ children }: { children: ReactNode }) {
  return (
    <ToastProvider>
      <SessionProvider>{children}</SessionProvider>
    </ToastProvider>
  );
}
