// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import NewMonitorPage from "./new/page";
import EditMonitorPage from "./[id]/edit/page";

const mocks = vi.hoisted(() => ({
	ensureWorkspace: vi.fn().mockResolvedValue("ws-1"),
	getUsage: vi.fn(),
	getMonitor: vi.fn(),
	createMonitor: vi.fn(),
	updateMonitor: vi.fn(),
	brandInfo: vi.fn().mockRejectedValue(new Error("skip")),
	routerPush: vi.fn(),
}));

vi.mock("next/navigation", () => ({
	useParams: () => ({ id: "mon-1" }),
	useRouter: () => ({ push: mocks.routerPush }),
}));

vi.mock("@/lib/workspace", () => ({
	ensureWorkspace: mocks.ensureWorkspace,
}));

vi.mock("@/lib/query-cache", () => ({
	fetchCached: (_key: string, fn: () => Promise<unknown>) => fn(),
	invalidateCachePrefix: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
	api: {
		getUsage: mocks.getUsage,
		getMonitor: mocks.getMonitor,
		createMonitor: mocks.createMonitor,
		updateMonitor: mocks.updateMonitor,
		brandInfo: mocks.brandInfo,
	},
}));

vi.mock("@/lib/brand", () => ({
	brandLogoUrl: () => null,
	brandPreviewUrl: () => null,
	normalizeBrandLookupUrl: () => null,
}));

describe("NewMonitorPage and EditMonitorPage parity (#118)", () => {
	afterEach(() => {
		cleanup();
		vi.clearAllMocks();
	});

	it("NewMonitorPage uses workspace min_check_interval_minutes and submits screenshots_enabled, tags, and timeout_seconds", async () => {
		mocks.getUsage.mockResolvedValue({
			workspace_id: "ws-1",
			period_start: "2026-12-01",
			checks_count: 0,
			checks_limit: 1000,
			notifications_count: 0,
			storage_bytes: 0,
			max_monitors: 50,
			min_check_interval_minutes: 5,
		});
		mocks.createMonitor.mockResolvedValue({ id: "mon-new" });

		render(<NewMonitorPage />);

		await waitFor(() => {
			expect(screen.getByLabelText("Check interval (minutes, 5–1440)")).toBeTruthy();
		});

		fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Acme Pricing" } });
		fireEvent.change(screen.getByLabelText("URL"), { target: { value: "acme.com/pricing" } });
		fireEvent.change(screen.getByLabelText("Check interval (minutes, 5–1440)"), {
			target: { value: "5" },
		});
		fireEvent.click(screen.getByLabelText(/Capture screenshots on changes/));
		fireEvent.change(screen.getByLabelText("Tags (optional)"), {
			target: { value: "Pricing, Tier-1, pricing" },
		});
		fireEvent.change(screen.getByLabelText("Request timeout (seconds, 5–120)"), {
			target: { value: "45" },
		});

		fireEvent.click(screen.getByRole("button", { name: "Create monitor" }));

		await waitFor(() => {
			expect(mocks.createMonitor).toHaveBeenCalledWith(
				"ws-1",
				expect.objectContaining({
					name: "Acme Pricing",
					url: "https://acme.com/pricing",
					schedule_interval_minutes: 5,
					timeout_seconds: 45,
					screenshots_enabled: true,
					tags: ["pricing", "tier-1"],
				}),
			);
		});
	});

	it("EditMonitorPage exposes dynamic min interval, screenshots_enabled, tags, timeout_seconds, IGNORE_PRESETS, and SelectorPicker", async () => {
		mocks.getUsage.mockResolvedValue({
			workspace_id: "ws-1",
			period_start: "2026-12-01",
			checks_count: 0,
			checks_limit: 1000,
			notifications_count: 0,
			storage_bytes: 0,
			max_monitors: 50,
			min_check_interval_minutes: 5,
		});
		mocks.getMonitor.mockResolvedValue({
			id: "mon-1",
			workspace_id: "ws-1",
			name: "Blog",
			url: "https://example.com/blog",
			mode: "page_content",
			css_selector: null,
			schedule_interval_minutes: 60,
			timezone: "UTC",
			next_run_at: "2026-12-03T01:00:00Z",
			enabled: true,
			config_version: 1,
			js_required: false,
			screenshots_enabled: true,
			tags: ["competitor"],
			ignore_selectors: [],
			ignore_regexes: [],
			created_at: "2026-12-01T00:00:00Z",
			latest_change: null,
		});
		mocks.updateMonitor.mockResolvedValue({});

		render(<EditMonitorPage />);

		await waitFor(() => {
			expect(screen.getByLabelText("Check interval (minutes, 5–1440)")).toBeTruthy();
		});

		const screenshotBox = screen.getByLabelText(/Capture screenshots on changes/) as HTMLInputElement;
		expect(screenshotBox.checked).toBe(true);
		const tagsInput = screen.getByLabelText("Tags (optional)") as HTMLInputElement;
		expect(tagsInput.value).toBe("competitor");

		// IGNORE_PRESETS parity on edit page
		fireEvent.click(screen.getByRole("button", { name: "+ cookies" }));
		const ignoreBox = screen.getByLabelText(/Ignore CSS selectors/) as HTMLTextAreaElement;
		expect(ignoreBox.value).toContain(".cookie-banner");

		// SelectorPicker parity when switching to list_items
		fireEvent.change(screen.getByLabelText("Mode"), { target: { value: "list_items" } });
		expect(screen.getByRole("button", { name: "Pick element visually instead" })).toBeTruthy();

		// Update fields and save
		fireEvent.change(screen.getByLabelText("List CSS selector (required for List items)"), {
			target: { value: "article h2 a" },
		});
		fireEvent.change(screen.getByLabelText("Check interval (minutes, 5–1440)"), {
			target: { value: "5" },
		});
		fireEvent.change(tagsInput, { target: { value: "Competitor, Blog" } });
		fireEvent.change(screen.getByLabelText("Request timeout (seconds, 5–120)"), {
			target: { value: "60" },
		});

		fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

		await waitFor(() => {
			expect(mocks.updateMonitor).toHaveBeenCalledWith(
				"ws-1",
				"mon-1",
				expect.objectContaining({
					mode: "list_items",
					css_selector: "article h2 a",
					schedule_interval_minutes: 5,
					timeout_seconds: 60,
					screenshots_enabled: true,
					tags: ["competitor", "blog"],
				}),
			);
		});
	});
});
