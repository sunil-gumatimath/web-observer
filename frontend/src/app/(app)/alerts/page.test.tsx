// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AlertsPage from "./page";

const mocks = vi.hoisted(() => ({
  readCache: vi.fn<(key: string) => unknown>((key: string) => {
    if (key === "activeWorkspaceId") return { data: "ws-1" };
    if (key === "activeWorkspaceUid") return { data: null };
    if (key === "alerts:ws-1:unread:100") return { data: [], updatedAt: "2026-12-01T00:00:00Z" };
    return undefined;
  }),
  fetchCached: vi.fn<(key: string) => Promise<unknown>>(async (key: string) => {
    if (key === "alertsSummary:ws-1") return { total: 0, unread: 0, noise: 0 };
    return [];
  }),
  ensureWorkspace: vi.fn().mockResolvedValue("ws-1"),
  markChangeRead: vi.fn().mockResolvedValue({}),
  getChange: vi.fn().mockResolvedValue({
    id: "noise-1",
    workspace_id: "ws-1",
    monitor_id: "mon-1",
    run_id: "run-1",
    previous_snapshot_id: null,
    new_snapshot_id: "snap-2",
    previous_hash: "h1",
    new_hash: "h2",
    diff_summary: "noise diff",
    ai_summary: "[AI triage] Ignored\nFooter date updated",
    change_category: "other",
    title: null,
    impact: "low",
    confidence: 0.9,
    is_noise: true,
    is_read: false,
    created_at: "2026-12-07T00:00:00Z",
    diff: "--- a\n+++ b\n@@ -1 +1 @@\n-old\n+new",
    previous_text: "old",
    new_text: "new",
    mode: "page_content",
    screenshot_url: null,
    previous_screenshot_url: null,
    diff_screenshot_url: null,
  }),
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

vi.mock("@/lib/api", () => ({
  brandAssetUrl: (p?: string | null) => (p ? `/api/assets/${p}` : null),
  screenshotUrl: () => null,
  api: {
    listAlerts: vi.fn().mockResolvedValue([]),
    alertsSummary: vi.fn().mockResolvedValue({ total: 0, unread: 0, noise: 0 }),
    listMonitors: vi.fn().mockResolvedValue([]),
    markChangeRead: mocks.markChangeRead,
    markChangeNoise: vi.fn().mockResolvedValue({}),
    markAllAlertsRead: vi.fn().mockResolvedValue({ total: 0, unread: 0, noise: 0 }),
    getChange: mocks.getChange,
    exportChanges: vi.fn(),
  },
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

const DEFAULT_CHANGE_DETAIL = {
  id: "noise-1",
  workspace_id: "ws-1",
  monitor_id: "mon-1",
  run_id: "run-1",
  previous_snapshot_id: null,
  new_snapshot_id: "snap-2",
  previous_hash: "h1",
  new_hash: "h2",
  diff_summary: "noise diff",
  ai_summary: "[AI triage] Ignored\nFooter date updated",
  change_category: "other",
  title: null,
  impact: "low",
  confidence: 0.9,
  is_noise: true,
  is_read: false,
  created_at: "2026-12-07T00:00:00Z",
  diff: "--- a\n+++ b\n@@ -1 +1 @@\n-old\n+new",
  previous_text: "old",
  new_text: "new",
  mode: "page_content",
  screenshot_url: null,
  previous_screenshot_url: null,
  diff_screenshot_url: null,
};

beforeEach(() => {
  mocks.readCache.mockImplementation((key: string) => {
    if (key === "activeWorkspaceId") return { data: "ws-1" };
    if (key === "activeWorkspaceUid") return { data: null };
    if (key === "alerts:ws-1:unread:100") return { data: [], updatedAt: "2026-12-01T00:00:00Z" };
    return undefined;
  });
  mocks.fetchCached.mockImplementation(async (key: string) => {
    if (key === "alertsSummary:ws-1") return { total: 0, unread: 0, noise: 0 };
    return [];
  });
  mocks.ensureWorkspace.mockResolvedValue("ws-1");
  mocks.markChangeRead.mockResolvedValue({});
  mocks.getChange.mockResolvedValue(DEFAULT_CHANGE_DETAIL);
});

afterEach(() => {
  window.history.replaceState({}, "", "/");
  cleanup();
  vi.clearAllMocks();
});

describe("AlertsPage cache hydration", () => {
  it("loads the tab selected by the deep link after hydration", async () => {
    window.history.replaceState({}, "", "/alerts?tab=unread");

    render(<AlertsPage />);

    await waitFor(() => {
      expect(mocks.fetchCached).toHaveBeenCalledWith(
        "alerts:ws-1:unread:100",
        expect.any(Function),
        expect.any(Object),
      );
    });
  });

  it("does not decrement unread summary when marking or expanding a noise alert (#149)", async () => {
    const unreadNoiseAlert = {
      id: "noise-1",
      workspace_id: "ws-1",
      monitor_id: "mon-1",
      run_id: "run-1",
      previous_snapshot_id: null,
      new_snapshot_id: "snap-2",
      previous_hash: "h1",
      new_hash: "h2",
      diff_summary: "noise diff",
      ai_summary: "[AI triage] Footer date\nFooter updated",
      change_category: "other",
      title: null,
      impact: "low",
      confidence: 0.9,
      is_noise: true,
      is_read: false,
      created_at: "2026-12-07T00:00:00Z",
      monitor_name: "Docs Monitor",
      monitor_url: "https://example.com/docs",
      monitor_brand: null,
    };

    mocks.readCache.mockImplementation((key: string) => {
      if (key === "activeWorkspaceId") return { data: "ws-1" };
      if (key === "activeWorkspaceUid") return { data: null };
      return undefined;
    });
    mocks.fetchCached.mockImplementation(async (key: string) => {
      if (key === "alertsSummary:ws-1") return { total: 2, unread: 1, noise: 1 };
      if (key.startsWith("alerts:ws-1:noise:")) return [unreadNoiseAlert];
      return [];
    });

    window.history.replaceState({}, "", "/alerts?tab=noise");
    render(<AlertsPage />);

    await waitFor(() => {
      expect(screen.getByText("Docs Monitor")).toBeTruthy();
    });
    expect(screen.getByText("Unread · 1")).toBeTruthy();

    // Expanding an unread noise alert auto-marks it read without subtracting from signal unread.
    fireEvent.click(screen.getByRole("button", { name: "Show changes" }));
    await waitFor(() => {
      expect(mocks.markChangeRead).toHaveBeenCalledWith("ws-1", "noise-1", true);
    });
    expect(screen.getByText("Unread · 1")).toBeTruthy();

    // Explicitly toggling Read/Unread on the noise alert also keeps signal unread at 1.
    fireEvent.click(screen.getByRole("button", { name: "Unread" }));
    await waitFor(() => {
      expect(mocks.markChangeRead).toHaveBeenCalledWith("ws-1", "noise-1", false);
    });
    expect(screen.getByText("Unread · 1")).toBeTruthy();
  });

  it("still decrements unread summary when marking a signal alert read", async () => {
    const unreadSignalAlert = {
      id: "sig-1",
      workspace_id: "ws-1",
      monitor_id: "mon-1",
      run_id: "run-1",
      previous_snapshot_id: null,
      new_snapshot_id: "snap-2",
      previous_hash: "h1",
      new_hash: "h2",
      diff_summary: "price changed",
      ai_summary: "Price increased",
      change_category: "pricing",
      title: "Pricing update",
      impact: "high",
      confidence: 0.95,
      is_noise: false,
      is_read: false,
      created_at: "2026-12-07T00:00:00Z",
      monitor_name: "Pricing Monitor",
      monitor_url: "https://example.com/pricing",
      monitor_brand: null,
    };

    mocks.readCache.mockImplementation((key: string) => {
      if (key === "activeWorkspaceId") return { data: "ws-1" };
      if (key === "activeWorkspaceUid") return { data: null };
      return undefined;
    });
    mocks.fetchCached.mockImplementation(async (key: string) => {
      if (key === "alertsSummary:ws-1") return { total: 2, unread: 1, noise: 1 };
      if (key.startsWith("alerts:ws-1:signal:")) return [unreadSignalAlert];
      return [];
    });

    window.history.replaceState({}, "", "/alerts");
    render(<AlertsPage />);

    await waitFor(() => {
      expect(screen.getByText("Pricing Monitor")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Read" }));
    await waitFor(() => {
      expect(mocks.markChangeRead).toHaveBeenCalledWith("ws-1", "sig-1", true);
    });
    expect(screen.getByText("Unread · 0")).toBeTruthy();
  });

  it("reconciles unread summary when noise alert is restored to signal while getChange is pending", async () => {
    const unreadNoiseAlert = {
      id: "noise-1",
      workspace_id: "ws-1",
      monitor_id: "mon-1",
      run_id: "run-1",
      previous_snapshot_id: null,
      new_snapshot_id: "snap-2",
      previous_hash: "h1",
      new_hash: "h2",
      diff_summary: "noise diff",
      ai_summary: "[AI triage] Footer date\nFooter updated",
      change_category: "other",
      title: null,
      impact: "low",
      confidence: 0.9,
      is_noise: true,
      is_read: false,
      created_at: "2026-12-07T00:00:00Z",
      monitor_name: "Docs Monitor",
      monitor_url: "https://example.com/docs",
      monitor_brand: null,
    };

    let resolveDetail!: (value: unknown) => void;
    mocks.getChange.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveDetail = resolve;
        }),
    );

    let restoredSignal = false;
    mocks.readCache.mockImplementation((key: string) => {
      if (key === "activeWorkspaceId") return { data: "ws-1" };
      if (key === "activeWorkspaceUid") return { data: null };
      return undefined;
    });
    mocks.fetchCached.mockImplementation(async (key: string) => {
      if (key === "alertsSummary:ws-1") {
        return restoredSignal
          ? { total: 1, unread: 1, noise: 0 }
          : { total: 1, unread: 0, noise: 1 };
      }
      if (key.startsWith("alerts:ws-1:noise:")) {
        return restoredSignal ? [] : [unreadNoiseAlert];
      }
      if (key.startsWith("alerts:ws-1:signal:")) {
        return restoredSignal ? [{ ...unreadNoiseAlert, is_noise: false }] : [];
      }
      return [];
    });

    const { api } = await import("@/lib/api");
    vi.mocked(api.markChangeNoise).mockImplementationOnce(async () => {
      restoredSignal = true;
      return { ...unreadNoiseAlert, is_noise: false };
    });

    window.history.replaceState({}, "", "/alerts?tab=noise");
    render(<AlertsPage />);

    await waitFor(() => {
      expect(screen.getByText("Docs Monitor")).toBeTruthy();
    });
    expect(screen.getByText("Unread · 0")).toBeTruthy();

    // Start expanding inline diff (getChange stays pending).
    fireEvent.click(screen.getByRole("button", { name: "Show changes" }));
    // Restore to signal while getChange is pending.
    fireEvent.click(screen.getByRole("button", { name: "Signal" }));

    await waitFor(() => {
      expect(api.markChangeNoise).toHaveBeenCalledWith("ws-1", "noise-1", false);
    });
    // Wait for the Noise tab reload to remove the restored alert from the list and bump unread to 1
    // before the stale pre-restore getChange response resolves.
    await waitFor(() => {
      expect(screen.queryByText("Docs Monitor")).toBeNull();
      expect(screen.getByText("Unread · 1")).toBeTruthy();
    });

    resolveDetail({
      id: "noise-1",
      workspace_id: "ws-1",
      monitor_id: "mon-1",
      run_id: "run-1",
      previous_snapshot_id: null,
      new_snapshot_id: "snap-2",
      previous_hash: "h1",
      new_hash: "h2",
      diff_summary: "noise diff",
      ai_summary: "Footer updated",
      change_category: "other",
      title: null,
      impact: "low",
      confidence: 0.9,
      is_noise: true,
      is_read: false,
      created_at: "2026-12-07T00:00:00Z",
      diff: "--- a\n+++ b",
      previous_text: "old",
      new_text: "new",
      mode: "page_content",
      screenshot_url: null,
      previous_screenshot_url: null,
      diff_screenshot_url: null,
    });

    await waitFor(() => {
      expect(mocks.markChangeRead).toHaveBeenCalledWith("ws-1", "noise-1", true);
    });
    await waitFor(() => {
      expect(screen.getByText("Unread · 0")).toBeTruthy();
    });
  });
});
