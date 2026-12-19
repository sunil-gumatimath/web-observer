import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/config", () => ({
  config: {
    apiBaseUrl: "https://api.example.test",
    internalToken: "test-internal-token",
    devModeEnabled: true,
  },
}));

import { api, onUnauthorized, resetAuthStatusCache, screenshotUrl } from "@/lib/api";

describe("api.askChangeAi", () => {
  afterEach(() => {
    resetAuthStatusCache();
    vi.restoreAllMocks();
  });

  it("posts the prompt to the authenticated workspace change endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/auth/status")) {
        return new Response(JSON.stringify({ github_oauth_enabled: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ text: "AI response" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    await expect(api.askChangeAi("workspace-1", "change-2", "Explain this")).resolves.toEqual({
      text: "AI response",
    });

    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/changes/change-2/ask-ai",
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        body: JSON.stringify({ prompt: "Explain this" }),
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          "X-Internal-Token": "test-internal-token",
        },
      }),
    );
  });
});

describe("api authenticated exports", () => {
  const mockFetchWithAuthStatus = (factory: () => Response) =>
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).endsWith("/api/v1/auth/status")) {
        return new Response(JSON.stringify({ github_oauth_enabled: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return factory();
    });

  afterEach(() => {
    resetAuthStatusCache();
    vi.restoreAllMocks();
  });

  it("fetches run-log export as a blob with auth headers and every filter in the query", async () => {
    const csv = "run_id,status\nrun-1,succeeded\n";
    const fetchMock = mockFetchWithAuthStatus(
      () =>
        new Response(csv, {
          status: 200,
          headers: { "Content-Type": "text/csv" },
        }),
    );

    const blob = await api.exportRunLogs(
      "workspace-1",
      {
        monitorId: "monitor-1",
        outcome: "failed",
        from: "2026-01-01",
        to: "2026-01-31",
      },
      "json",
    );

    expect(await blob.text()).toBe(csv);
    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/export/runs?format=json&monitor_id=monitor-1&outcome=failed&date_from=2026-01-01&date_to=2026-01-31",
      expect.objectContaining({
        cache: "no-store",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-Internal-Token": "test-internal-token",
        },
      }),
    );
  });

  it("exports monitors as CSV by default and uses the internal-token header", async () => {
    const fetchMock = mockFetchWithAuthStatus(
      () => new Response("id,name\n1,Monitor\n", { status: 200 }),
    );

    await api.exportMonitors("workspace-1");

    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/export/monitors?format=csv",
      expect.objectContaining({
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-Internal-Token": "test-internal-token",
        },
      }),
    );
  });

  it("exports changes with auth headers", async () => {
    const fetchMock = mockFetchWithAuthStatus(() => new Response("[]", { status: 200 }));

    await api.exportChanges("workspace-1");

    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/export/changes",
      expect.objectContaining({
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-Internal-Token": "test-internal-token",
        },
      }),
    );
  });

  it("turns a non-OK export response into an ApiError", async () => {
    mockFetchWithAuthStatus(
      () => new Response(JSON.stringify({ detail: "forbidden" }), { status: 403 }),
    );

    await expect(api.exportMonitors("workspace-1")).rejects.toMatchObject({
      status: 403,
    });
  });
});

function mockFetchWithAuthStatus(factory: () => Response) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    if (String(input).endsWith("/api/v1/auth/status")) {
      return new Response(JSON.stringify({ github_oauth_enabled: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return factory();
  });
}

describe("api.listAlerts filters", () => {
  afterEach(() => {
    resetAuthStatusCache();
    vi.restoreAllMocks();
  });

  it("propagates unread/noise/limit into the query instead of client-side filtering", async () => {
    const fetchMock = mockFetchWithAuthStatus(() => new Response("[]", { status: 200 }));

    await api.listAlerts("workspace-1", {
      unread_only: true,
      include_noise: true,
      limit: 200,
    });

    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/alerts?unread_only=true&include_noise=true&limit=200",
      expect.objectContaining({
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-Internal-Token": "test-internal-token",
        },
      }),
    );
  });
});

describe("api.discoverSitemap", () => {
  afterEach(() => {
    resetAuthStatusCache();
    vi.restoreAllMocks();
  });

  it("defaults max_urls to 200 within the backend SitemapDiscoverIn cap", async () => {
    const fetchMock = mockFetchWithAuthStatus(
      () =>
        new Response(JSON.stringify({ urls: [], sitemap_url: null, total: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );

    await api.discoverSitemap("workspace-1", "https://example.com");

    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/monitors/discover-sitemap",
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        body: JSON.stringify({ url: "https://example.com", max_urls: 200 }),
      }),
    );
  });

  it("forwards an explicit maxUrls override", async () => {
    const fetchMock = mockFetchWithAuthStatus(
      () =>
        new Response(JSON.stringify({ urls: [], sitemap_url: null, total: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );

    await api.discoverSitemap("workspace-1", "https://example.com", 50);

    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/workspaces/workspace-1/monitors/discover-sitemap",
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        body: JSON.stringify({ url: "https://example.com", max_urls: 50 }),
      }),
    );
  });
});

describe("screenshotUrl", () => {
  const originalCdn = process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL;

  afterEach(() => {
    if (originalCdn === undefined) {
      delete process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL;
    } else {
      process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL = originalCdn;
    }
  });

  it("uses signed proxy URL when NEXT_PUBLIC_SCREENSHOT_CDN_URL is unset", () => {
    delete process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL;
    expect(
      screenshotUrl(
        "screenshots/m1/run1.png",
        "/api/v1/public/assets/screenshots/m1/run1.png?exp=123&sig=abc",
      ),
    ).toBe("https://api.example.test/api/v1/public/assets/screenshots/m1/run1.png?exp=123&sig=abc");
  });

  it("returns absolute presigned URL verbatim when CDN is unset", () => {
    delete process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL;
    expect(
      screenshotUrl(
        "screenshots/m1/run1.png",
        "https://s3.example.test/bucket/screenshots/m1/run1.png?X-Amz-Signature=xyz",
      ),
    ).toBe("https://s3.example.test/bucket/screenshots/m1/run1.png?X-Amz-Signature=xyz");
  });

  it("uses NEXT_PUBLIC_SCREENSHOT_CDN_URL for object keys and falls back to signedUrl when path is null", () => {
    process.env.NEXT_PUBLIC_SCREENSHOT_CDN_URL = "https://cdn.example.test/";
    expect(
      screenshotUrl(
        "screenshots/m1/run 1.png",
        "/api/v1/public/assets/screenshots/m1/run%201.png?exp=123&sig=abc",
      ),
    ).toBe("https://cdn.example.test/screenshots/m1/run%201.png");
    expect(
      screenshotUrl(null, "/api/v1/public/assets/screenshots/m1/run1.png?exp=123&sig=abc"),
    ).toBe("https://api.example.test/api/v1/public/assets/screenshots/m1/run1.png?exp=123&sig=abc");
  });
});

describe("onUnauthorized", () => {
  afterEach(() => {
    resetAuthStatusCache();
    vi.restoreAllMocks();
  });

  it("notifies listeners when an authenticated request gets a 401", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).endsWith("/api/v1/auth/status")) {
        return new Response(JSON.stringify({ github_oauth_enabled: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "Not authenticated" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      });
    });

    const seen: string[] = [];
    const unsubscribe = onUnauthorized(() => seen.push("hit"));
    try {
      await expect(api.me()).rejects.toThrow();
    } finally {
      unsubscribe();
    }
    expect(seen).toEqual(["hit"]);
  });

  it("does not notify listeners for non-401 failures", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).endsWith("/api/v1/auth/status")) {
        return new Response(JSON.stringify({ github_oauth_enabled: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "boom" }), {
        status: 500,
        headers: { "Content-Type": "application/json" },
      });
    });

    const seen: string[] = [];
    const unsubscribe = onUnauthorized(() => seen.push("hit"));
    try {
      await expect(api.me()).rejects.toThrow();
    } finally {
      unsubscribe();
    }
    expect(seen).toEqual([]);
  });
});

