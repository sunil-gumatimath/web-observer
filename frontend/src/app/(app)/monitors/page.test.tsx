// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import MonitorsPage from "./page";

const mocks = vi.hoisted(() => ({
	routerPush: vi.fn(),
	routerPrefetch: vi.fn(),
	ensureWorkspace: vi.fn().mockResolvedValue("ws-1"),
	readCache: vi.fn(() => undefined),
	fetchCached: vi.fn(),
}));

vi.mock("next/navigation", () => ({
	useRouter: () => ({ push: mocks.routerPush, prefetch: mocks.routerPrefetch }),
}));

vi.mock("next/link", () => ({
	default: ({ href, children }: { href: string; children: ReactNode }) => (
		<a href={href}>{children}</a>
	),
}));

vi.mock("@/lib/workspace", () => ({
	ensureWorkspace: mocks.ensureWorkspace,
}));

vi.mock("@/lib/query-cache", () => ({
	readCache: mocks.readCache,
	fetchCached: mocks.fetchCached,
	invalidateCachePrefix: vi.fn(),
}));

vi.mock("@/lib/use-auto-refresh", () => ({ useAutoRefresh: vi.fn() }));
vi.mock("@/lib/use-page-title", () => ({ usePageTitle: vi.fn() }));
vi.mock("@/components/toasts", () => ({
	useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));

const SAMPLE_MONITORS = [
	{
		id: "mon-1",
		workspace_id: "ws-1",
		name: "Pricing Page",
		url: "https://example.com/pricing",
		mode: "page_content" as const,
		css_selector: null,
		schedule_interval_minutes: 60,
		timezone: "UTC",
		next_run_at: "2026-12-08T00:00:00Z",
		enabled: true,
		config_version: 1,
		screenshots_enabled: false,
		created_at: "2026-12-01T00:00:00Z",
		latest_change: null,
	},
	{
		id: "mon-2",
		workspace_id: "ws-1",
		name: "Hero Visual",
		url: "https://example.com/hero",
		mode: "visual" as const,
		css_selector: null,
		schedule_interval_minutes: 60,
		timezone: "UTC",
		next_run_at: "2026-12-08T00:00:00Z",
		enabled: true,
		config_version: 1,
		screenshots_enabled: true,
		created_at: "2026-12-01T00:00:00Z",
		latest_change: null,
	},
];

describe("MonitorsPage mode query validation (#150)", () => {
	afterEach(() => {
		window.history.replaceState({}, "", "/");
		cleanup();
		vi.clearAllMocks();
	});

	it("falls back to all when ?mode= is unknown", async () => {
		mocks.fetchCached.mockResolvedValue(SAMPLE_MONITORS);
		window.history.replaceState({}, "", "/monitors?mode=nonsense%20value");

		render(<MonitorsPage />);

		await waitFor(() => {
			expect(screen.getByText("2 of 2 monitors")).toBeTruthy();
			expect(window.location.search).toBe("");
		});
		const select = screen.getByLabelText("Filter by mode") as HTMLSelectElement;
		expect(select.value).toBe("all");
	});

	it("keeps valid ?mode= filters active", async () => {
		mocks.fetchCached.mockResolvedValue(SAMPLE_MONITORS);
		window.history.replaceState({}, "", "/monitors?mode=visual");

		render(<MonitorsPage />);

		await waitFor(() => {
			expect(screen.getByText("1 of 2 monitors")).toBeTruthy();
		});
		const select = screen.getByLabelText("Filter by mode") as HTMLSelectElement;
		expect(select.value).toBe("visual");
		expect(window.location.search).toBe("?mode=visual");
	});
});
