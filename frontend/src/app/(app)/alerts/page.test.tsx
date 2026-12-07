// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import AlertsPage from "./page";

const mocks = vi.hoisted(() => ({
  readCache: vi.fn((key: string) => {
    if (key === "activeWorkspaceId") return { data: "ws-1" };
    if (key === "activeWorkspaceUid") return { data: null };
    if (key === "alerts:ws-1:unread:100") return { data: [], updatedAt: "2026-12-01T00:00:00Z" };
    return undefined;
  }),
  fetchCached: vi.fn(async (key: string) => {
    if (key === "alertsSummary:ws-1") return { total: 0, unread: 0, noise: 0 };
    return [];
  }),
  ensureWorkspace: vi.fn().mockResolvedValue("ws-1"),
}));

vi.mock("@/lib/query-cache", () => ({
  readCache: mocks.readCache,
  fetchCached: mocks.fetchCached,
  invalidateCachePrefix: vi.fn(),
}));

vi.mock("@/lib/workspace", () => ({
  ensureWorkspace: mocks.ensureWorkspace,
  invalidateWorkspace: vi.fn(),
}));

vi.mock("@/lib/use-auto-refresh", () => ({ useAutoRefresh: vi.fn() }));
vi.mock("@/lib/use-page-title", () => ({ usePageTitle: vi.fn() }));
vi.mock("@/components/toasts", () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));
vi.mock("next/link", () => ({
  default: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("AlertsPage cache hydration", () => {
  it("reads the cache for the tab selected by the deep link", () => {
    window.history.replaceState({}, "", "/alerts?tab=unread");

    render(<AlertsPage />);

    expect(mocks.readCache).toHaveBeenCalledWith("alerts:ws-1:unread:100");
    expect(mocks.readCache).not.toHaveBeenCalledWith("alerts:ws-1:signal:100");
  });
});
