// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MonitorDetailPage from "./page";

const mocks = vi.hoisted(() => ({
	ensureWorkspace: vi.fn().mockResolvedValue("ws-1"),
	getMonitor: vi.fn(),
	listRuns: vi.fn().mockResolvedValue([]),
	listChanges: vi.fn().mockResolvedValue([]),
	listShareLinks: vi.fn().mockResolvedValue([]),
	getSnapshot: vi.fn().mockResolvedValue(null),
	createShareLink: vi.fn(),
	revokeShareLink: vi.fn().mockResolvedValue(undefined),
	streamMonitorEvents: vi.fn().mockResolvedValue(undefined),
	badgeUrl: vi.fn().mockReturnValue("/badge.svg"),
	me: vi.fn(),
	listMembers: vi.fn(),
	routerPush: vi.fn(),
	routerReplace: vi.fn(),
}));

vi.mock("next/navigation", () => ({
	useParams: () => ({ id: "mon-1" }),
	useRouter: () => ({ push: mocks.routerPush, replace: mocks.routerReplace }),
	useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/workspace", () => ({
	ensureWorkspace: mocks.ensureWorkspace,
}));

vi.mock("@/lib/api", () => ({
	ApiError: class ApiError extends Error {
		status: number;
		body: unknown;
		constructor(status: number, message: string, body: unknown = null) {
			super(message);
			this.status = status;
			this.body = body;
		}
	},
	brandAssetUrl: (p?: string | null) => (p ? `/api/assets/${p}` : null),
	screenshotUrl: (k: string) => `/api/assets/${k}`,
	api: {
		getMonitor: mocks.getMonitor,
		listRuns: mocks.listRuns,
		listChanges: mocks.listChanges,
		listShareLinks: mocks.listShareLinks,
		getSnapshot: mocks.getSnapshot,
		createShareLink: mocks.createShareLink,
		revokeShareLink: mocks.revokeShareLink,
		streamMonitorEvents: mocks.streamMonitorEvents,
		badgeUrl: mocks.badgeUrl,
		me: mocks.me,
		listMembers: mocks.listMembers,
	},
}));

const BASE_MONITOR = {
	id: "mon-1",
	workspace_id: "ws-1",
	name: "Pricing monitor",
	url: "https://example.com/pricing",
	mode: "page_content" as const,
	css_selector: null,
	schedule_interval_minutes: 60,
	timezone: "UTC",
	next_run_at: "2026-12-03T01:00:00Z",
	enabled: true,
	config_version: 1,
	screenshots_enabled: false,
	created_at: "2026-12-01T00:00:00Z",
	latest_change: null,
};

describe("MonitorDetailPage (#117, #118)", () => {
	beforeEach(() => {
		mocks.ensureWorkspace.mockResolvedValue("ws-1");
		mocks.listRuns.mockResolvedValue([]);
		mocks.listChanges.mockResolvedValue([]);
		mocks.listShareLinks.mockResolvedValue([]);
		mocks.getSnapshot.mockResolvedValue(null);
		mocks.revokeShareLink.mockResolvedValue(undefined);
		mocks.streamMonitorEvents.mockResolvedValue(undefined);
		mocks.badgeUrl.mockReturnValue("/badge.svg");
		mocks.me.mockResolvedValue({ id: "u-adm", is_internal: false });
		mocks.listMembers.mockResolvedValue([{ user_id: "u-adm", role: "admin" }]);
	});

	afterEach(() => {
		vi.useRealTimers();
		cleanup();
		vi.clearAllMocks();
	});

	it("lists share links with label, expiry, and status, and revokes them (#117)", async () => {
		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.listShareLinks.mockResolvedValue([
			{
				id: "link-active",
				monitor_id: "mon-1",
				token_prefix: "shr_live",
				enabled: true,
				expires_at: "2099-01-01T00:00:00Z",
				created_at: "2026-12-02T00:00:00Z",
				note: "Board stakeholders",
			},
			{
				id: "link-expired",
				monitor_id: "mon-1",
				token_prefix: "shr_old",
				enabled: true,
				expires_at: "2020-01-01T00:00:00Z",
				created_at: "2020-01-01T00:00:00Z",
				note: null,
			},
			{
				id: "link-disabled",
				monitor_id: "mon-1",
				token_prefix: "shr_off",
				enabled: false,
				expires_at: null,
				created_at: "2026-12-01T00:00:00Z",
				note: "Disabled link",
			},
		]);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share (1)" })).toBeTruthy();
		});

		fireEvent.click(screen.getByRole("button", { name: "Share (1)" }));

		await waitFor(() => {
			expect(screen.getByText("Board stakeholders")).toBeTruthy();
		});
		expect(screen.getByText("Link shr_old…")).toBeTruthy();
		expect(screen.getByText("Disabled link")).toBeTruthy();
		// Monitor status badge + status card + active share link badge all show "active"
		expect(screen.getAllByText("active").length).toBeGreaterThanOrEqual(3);
		expect(screen.getByText("expired")).toBeTruthy();
		expect(screen.getByText("disabled")).toBeTruthy();
		expect(screen.getByText(/No expiration/)).toBeTruthy();

		const revokeButtons = screen.getAllByRole("button", { name: "Revoke" }) as HTMLButtonElement[];
		expect(revokeButtons).toHaveLength(3);
		await waitFor(() => {
			expect(revokeButtons[0].disabled).toBe(false);
		});
		fireEvent.click(revokeButtons[0]);

		await waitFor(() => {
			expect(mocks.revokeShareLink).toHaveBeenCalledWith("ws-1", "mon-1", "link-active");
		});
		await waitFor(() => {
			expect(screen.queryByText("Board stakeholders")).toBeNull();
		});
	});

	it("creates a share link with selected expiration and shows the URL (#117)", async () => {
		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.listShareLinks.mockResolvedValue([]);
		mocks.createShareLink.mockResolvedValue({
			id: "link-new",
			monitor_id: "mon-1",
			token: "secret-tok",
			url: "/share/secret-tok",
			enabled: true,
			expires_at: "2027-01-02T00:00:00Z",
			created_at: "2026-12-03T00:00:00Z",
		});

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share" })).toBeTruthy();
		});
		fireEvent.click(screen.getByRole("button", { name: "Share" }));

		fireEvent.change(await screen.findByLabelText("Share link expiration"), {
			target: { value: "30" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Create share link" }));

		await waitFor(() => {
			expect(mocks.createShareLink).toHaveBeenCalledWith("ws-1", "mon-1", 30);
		});
		await waitFor(() => {
			expect(screen.getByText(/\/share\/secret-tok$/)).toBeTruthy();
		});
	});

	it("shows Visual diff section for visual mode even when screenshots_enabled is false (#118)", async () => {
		mocks.getMonitor.mockResolvedValue({
			...BASE_MONITOR,
			mode: "visual",
			screenshots_enabled: false,
		});

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(
				screen.getByText(/Screenshots attach to detected changes — none recorded yet/),
			).toBeTruthy();
		});
		expect(screen.getAllByText("Visual diff").length).toBeGreaterThanOrEqual(2);
	});

	it("updates share expiry badge and active count in place as time passes", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true });
		vi.setSystemTime(new Date("2026-12-03T00:00:00.000Z"));
		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.listShareLinks.mockResolvedValue([
			{
				id: "link-expiring",
				monitor_id: "mon-1",
				token_prefix: "shr_soon",
				enabled: true,
				expires_at: "2026-12-03T00:00:05.000Z",
				created_at: "2026-12-02T00:00:00.000Z",
				note: "Short-lived link",
			},
		]);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share (1)" })).toBeTruthy();
		});
		fireEvent.click(screen.getByRole("button", { name: "Share (1)" }));

		await waitFor(() => {
			expect(screen.getByText("Short-lived link")).toBeTruthy();
		});
		expect(screen.getAllByText("active").length).toBe(3);
		expect(screen.queryByText("expired")).toBeNull();

		const callsBeforeExpiry = mocks.listShareLinks.mock.calls.length;
		await act(async () => {
			await vi.advanceTimersByTimeAsync(5200);
		});

		expect(screen.getByText("expired")).toBeTruthy();
		expect(screen.getAllByText("active").length).toBe(2);
		expect(screen.getByRole("button", { name: "Share" })).toBeTruthy();
		expect(screen.queryByRole("button", { name: "Share (1)" })).toBeNull();
		expect(mocks.listShareLinks).toHaveBeenCalledTimes(callsBeforeExpiry);
	});

	it("does not restore a revoked share link when an earlier listShareLinks request resolves later", async () => {
		const link = {
			id: "link-race",
			monitor_id: "mon-1",
			token_prefix: "shr_race",
			enabled: true,
			expires_at: "2099-01-01T00:00:00.000Z",
			created_at: "2026-12-02T00:00:00.000Z",
			note: "In-flight link",
		};
		let resolveSlowRefresh!: (rows: (typeof link)[]) => void;
		const slowRefreshPromise = new Promise<(typeof link)[]>((resolve) => {
			resolveSlowRefresh = resolve;
		});

		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.listShareLinks
			.mockResolvedValueOnce([link])
			.mockReturnValueOnce(slowRefreshPromise);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share (1)" })).toBeTruthy();
		});

		fireEvent.click(screen.getByRole("button", { name: "Share (1)" }));
		expect(screen.getByText("In-flight link")).toBeTruthy();

		const revokeBtn = screen.getByRole("button", { name: "Revoke" }) as HTMLButtonElement;
		await waitFor(() => {
			expect(revokeBtn.disabled).toBe(false);
		});
		fireEvent.click(revokeBtn);

		await waitFor(() => {
			expect(mocks.revokeShareLink).toHaveBeenCalledWith("ws-1", "mon-1", "link-race");
		});
		await waitFor(() => {
			expect(screen.queryByText("In-flight link")).toBeNull();
		});

		await act(async () => {
			resolveSlowRefresh([link]);
			await Promise.resolve();
		});

		expect(screen.queryByText("In-flight link")).toBeNull();
		expect(screen.getByRole("button", { name: "Share" })).toBeTruthy();
	});

	it("labels multi-run baseline status as active/last-checked, hides duplicate Refresh brand, and uses non-visual VisualDiff copy", async () => {
		mocks.getMonitor.mockResolvedValue({
			...BASE_MONITOR,
			mode: "page_content",
			screenshots_enabled: true,
		});
		mocks.listRuns.mockResolvedValue([
			{
				id: "run-2",
				monitor_id: "mon-1",
				status: "succeeded",
				snapshot_id: "snap-2",
				http_status: 200,
				latency_ms: 400,
				finished_at: "2026-12-03T00:56:00Z",
				created_at: "2026-12-03T00:56:00Z",
			},
			{
				id: "run-1",
				monitor_id: "mon-1",
				status: "succeeded",
				snapshot_id: "snap-1",
				http_status: 200,
				latency_ms: 350,
				finished_at: "2026-12-03T00:46:00Z",
				created_at: "2026-12-03T00:46:00Z",
			},
		]);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByText(/Baseline active · last checked/)).toBeTruthy();
		});
		expect(screen.queryByText(/Baseline captured/)).toBeNull();
		expect(
			screen.getByText("Before/after change screenshots will appear here once changes are detected."),
		).toBeTruthy();
		expect(
			screen.queryByText("Screenshots will appear here once visual monitoring captures both states."),
		).toBeNull();
		expect(screen.queryByRole("button", { name: "Refresh brand" })).toBeNull();
		expect(screen.getByRole("button", { name: "Update preview" })).toBeTruthy();
	});

	it("hides share-link creation for non-admin members and labels default 30-day expiry", async () => {
		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.listShareLinks.mockResolvedValue([]);
		mocks.me.mockResolvedValue({ id: "u-mem", is_internal: false });
		mocks.listMembers.mockResolvedValue([{ user_id: "u-mem", role: "member" }]);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share" })).toBeTruthy();
		});
		fireEvent.click(screen.getByRole("button", { name: "Share" }));

		await waitFor(() => {
			expect(screen.getByText(/Ask a workspace admin to create new public share links/)).toBeTruthy();
		});
		expect(screen.queryByRole("button", { name: "Create share link" })).toBeNull();
	});

	it("shows 30-day default option instead of Never expires in share expiration picker", async () => {
		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.listShareLinks.mockResolvedValue([]);
		mocks.me.mockResolvedValue({ id: "u-adm", is_internal: false });
		mocks.listMembers.mockResolvedValue([{ user_id: "u-adm", role: "admin" }]);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share" })).toBeTruthy();
		});
		fireEvent.click(screen.getByRole("button", { name: "Share" }));

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Create share link" })).toBeTruthy();
		});
		expect(screen.queryByText("Never expires")).toBeNull();
		expect(screen.getByRole("option", { name: "Expires in 30 days (default)" })).toBeTruthy();
	});

	it("lets non-admin link creators revoke only their own share links (#171)", async () => {
		mocks.getMonitor.mockResolvedValue(BASE_MONITOR);
		mocks.me.mockResolvedValue({ id: "u-mem", is_internal: false });
		mocks.listMembers.mockResolvedValue([{ user_id: "u-mem", role: "member" }]);
		mocks.listShareLinks.mockResolvedValue([
			{
				id: "link-own",
				monitor_id: "mon-1",
				token_prefix: "shr_own",
				enabled: true,
				expires_at: "2099-01-01T00:00:00Z",
				created_at: "2026-12-02T00:00:00Z",
				created_by_user_id: "u-mem",
				note: "My link",
			},
			{
				id: "link-other",
				monitor_id: "mon-1",
				token_prefix: "shr_oth",
				enabled: true,
				expires_at: "2099-01-01T00:00:00Z",
				created_at: "2026-12-02T00:00:00Z",
				created_by_user_id: "u-adm",
				note: "Admin link",
			},
		]);

		render(<MonitorDetailPage />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Share (2)" })).toBeTruthy();
		});
		fireEvent.click(screen.getByRole("button", { name: "Share (2)" }));

		await waitFor(() => {
			expect(screen.getByText("My link")).toBeTruthy();
		});
		const revokeButtons = screen.getAllByRole("button", { name: "Revoke" }) as HTMLButtonElement[];
		expect(revokeButtons).toHaveLength(2);
		await waitFor(() => {
			expect(revokeButtons[0].disabled).toBe(false);
			expect(revokeButtons[1].disabled).toBe(true);
		});
	});
});
