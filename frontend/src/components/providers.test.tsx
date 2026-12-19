// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppSessionHydrator, Providers, useSession } from "@/components/providers";
import { getCurrentUserId, setCurrentUserId } from "@/lib/auth-token";
import { clearQueryCache, readCache, writeCache } from "@/lib/query-cache";
import { resetAuthStatusCache, type MeResponse } from "@/lib/api";

const me = (id: string): MeResponse => ({
  id,
  email: `${id}@example.com`,
  github_user_id: id,
  github_login: id,
  avatar_url: null,
  is_internal: false,
  workspaces: [],
});

const anonymousMe: MeResponse = {
  id: null,
  email: null,
  github_user_id: null,
  github_login: null,
  avatar_url: null,
  is_internal: false,
  workspaces: [],
};

describe("AppSessionHydrator", () => {
  beforeEach(() => {
    clearQueryCache();
    setCurrentUserId(null);
    resetAuthStatusCache();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("keeps a cached /me that belongs to the same account", () => {
    writeCache("me", me("user-1"));
    render(<AppSessionHydrator initialMe={me("user-1")}>{null}</AppSessionHydrator>);
    expect(readCache<MeResponse>("me")?.data.id).toBe("user-1");
  });

  it("overwrites a cached /me from a different account", () => {
    writeCache("me", me("old-user"));
    setCurrentUserId("old-user");
    render(<AppSessionHydrator initialMe={me("new-user")}>{null}</AppSessionHydrator>);
    expect(readCache<MeResponse>("me")?.data.id).toBe("new-user");
    expect(getCurrentUserId()).toBe("new-user");
  });

  it("overwrites a cached /me that has no user id", () => {
    writeCache("me", anonymousMe);
    render(<AppSessionHydrator initialMe={me("new-user")}>{null}</AppSessionHydrator>);
    expect(readCache<MeResponse>("me")?.data.id).toBe("new-user");
    expect(getCurrentUserId()).toBe("new-user");
  });

  it("does not re-hydrate stale initialMe after a mid-session 401 clears the session", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/v1/auth/status")) {
        return new Response(JSON.stringify({ github_oauth_enabled: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/v1/me")) {
        return new Response(JSON.stringify(me("user-1")), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "Session expired" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      });
    });

    function Probe() {
      const { isSignedIn, me: activeMe } = useSession();
      return (
        <div data-testid="state">{isSignedIn ? `in:${activeMe?.id}` : "out"}</div>
      );
    }

    render(
      <Providers>
        <AppSessionHydrator initialMe={me("user-1")}>
          <Probe />
        </AppSessionHydrator>
      </Providers>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("state").textContent).toBe("in:user-1");
    });

    // Simulate an authenticated API request returning 401 after revocation.
    const { api } = await import("@/lib/api");
    await act(async () => {
      await expect(api.getUsage("ws-1")).rejects.toThrow();
    });

    await waitFor(() => {
      expect(screen.getByTestId("state").textContent).toBe("out");
    });
    expect(readCache<MeResponse>("me")).toBeUndefined();
    expect(getCurrentUserId()).toBeNull();
    expect(fetchMock).toHaveBeenCalled();
  });
});
