import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { cookieStore, redirectMock, configState } = vi.hoisted(() => ({
  cookieStore: {
    get: vi.fn(),
  },
  redirectMock: vi.fn(() => {
    throw new Error("NEXT_REDIRECT");
  }),
  configState: {
    devModeEnabled: false,
    serverApiBaseUrl: "http://127.0.0.1:8002",
    sessionCookieName: "wo_session",
  },
}));

vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => cookieStore),
}));
vi.mock("next/navigation", () => ({
  redirect: redirectMock,
}));
vi.mock("@/lib/config", () => ({
  config: configState,
}));

import { requireSession } from "@/lib/server-auth";

describe("requireSession", () => {
  beforeEach(() => {
    cookieStore.get.mockReset();
    redirectMock.mockClear();
    configState.devModeEnabled = false;
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("redirects to /sign-in when production request has no session cookie", async () => {
    cookieStore.get.mockReturnValue(undefined);
    await expect(requireSession()).rejects.toThrow("NEXT_REDIRECT");
    expect(redirectMock).toHaveBeenCalledWith("/sign-in");
  });

  it("allows dev requests without a cookie when backend GitHub OAuth is disabled", async () => {
    configState.devModeEnabled = true;
    cookieStore.get.mockReturnValue(undefined);
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ github_oauth_enabled: false }), { status: 200 }),
    );
    await expect(requireSession()).resolves.toBeUndefined();
    expect(redirectMock).not.toHaveBeenCalled();
  });

  it("redirects in dev mode when backend GitHub OAuth is enabled and cookie is missing", async () => {
    configState.devModeEnabled = true;
    cookieStore.get.mockReturnValue(undefined);
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ github_oauth_enabled: true }), { status: 200 }),
    );
    await expect(requireSession()).rejects.toThrow("NEXT_REDIRECT");
    expect(redirectMock).toHaveBeenCalledWith("/sign-in");
  });

  it("passes when backend validates the forwarded session cookie", async () => {
    cookieStore.get.mockReturnValue({ value: "wos_valid" });
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ id: "u-1", workspaces: [] }), { status: 200 }),
    );
    await expect(requireSession()).resolves.toBeUndefined();
    expect(fetchSpy).toHaveBeenCalledWith(
      "http://127.0.0.1:8002/api/v1/me",
      expect.objectContaining({
        headers: { Cookie: "wo_session=wos_valid" },
        cache: "no-store",
      }),
    );
  });

  it("redirects when backend rejects the session cookie with 401", async () => {
    cookieStore.get.mockReturnValue({ value: "wos_expired" });
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Unauthorized" }), { status: 401 }),
    );
    await expect(requireSession()).rejects.toThrow("NEXT_REDIRECT");
    expect(redirectMock).toHaveBeenCalledWith("/sign-in");
  });

  it("redirects in prod when backend returns HTTP 200 non-JSON for /api/v1/me", async () => {
    cookieStore.get.mockReturnValue({ value: "wos_valid" });
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response("<html>not json</html>", {
        status: 200,
        headers: { "Content-Type": "text/html" },
      }),
    );
    await expect(requireSession()).rejects.toThrow("NEXT_REDIRECT");
    expect(redirectMock).toHaveBeenCalledWith("/sign-in");
  });

  it("redirects in prod when backend returns malformed JSON shape for /api/v1/me", async () => {
    cookieStore.get.mockReturnValue({ value: "wos_valid" });
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ id: "u-1" }), { status: 200 }),
    );
    await expect(requireSession()).rejects.toThrow("NEXT_REDIRECT");
    expect(redirectMock).toHaveBeenCalledWith("/sign-in");
  });
});
