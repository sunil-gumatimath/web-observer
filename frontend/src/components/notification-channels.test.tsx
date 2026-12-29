// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NotificationChannelsPanel } from "./notification-channels";

const mocks = vi.hoisted(() => ({
	listNotificationChannels: vi.fn(),
	testNotificationChannel: vi.fn(),
	getCachedMe: vi.fn(),
	listMembers: vi.fn(),
	toastError: vi.fn(),
}));

vi.mock("@/components/toasts", () => ({
	useToast: () => ({ success: vi.fn(), error: mocks.toastError }),
}));

vi.mock("@/lib/workspace", () => ({
	getCachedMe: mocks.getCachedMe,
}));

vi.mock("@/lib/api", () => ({
	api: {
		listNotificationChannels: mocks.listNotificationChannels,
		listMembers: mocks.listMembers,
		createNotificationChannel: vi.fn(),
		updateNotificationChannel: vi.fn(),
		testNotificationChannel: mocks.testNotificationChannel,
		deleteNotificationChannel: vi.fn(),
	},
}));

describe("NotificationChannelsPanel role gating", () => {
	afterEach(() => {
		cleanup();
		vi.clearAllMocks();
	});

	it("keeps channel list readable for non-admins while hiding mutation controls", async () => {
		mocks.listNotificationChannels.mockResolvedValue([
			{
				id: "ch-1",
				workspace_id: "ws-member",
				type: "slack",
				address: "https://hooks.slack.com/services/T0/B0/••••",
				enabled: true,
				created_at: "2026-12-01T00:00:00Z",
			},
		]);
		mocks.getCachedMe.mockResolvedValue({
			id: "user-member",
			email: "member@example.com",
			github_user_id: "u_m",
			is_internal: false,
			workspaces: [],
		});
		mocks.listMembers.mockResolvedValue([
			{ user_id: "user-member", email: "member@example.com", role: "member" },
		]);

		render(<NotificationChannelsPanel workspaceId="ws-member" />);

		await waitFor(() => {
			expect(screen.getByText("https://hooks.slack.com/services/T0/B0/••••")).toBeTruthy();
		});
		expect(screen.queryByRole("button", { name: "Disable" })).toBeNull();
		expect(screen.queryByRole("button", { name: "Send test" })).toBeNull();
		expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
		expect(screen.queryByRole("button", { name: "Add channel" })).toBeNull();
	});

	it("renders all channel management controls for workspace admins", async () => {
		mocks.listNotificationChannels.mockResolvedValue([
			{
				id: "ch-2",
				workspace_id: "ws-admin",
				type: "email",
				address: "alerts@example.com",
				enabled: true,
				created_at: "2026-12-01T00:00:00Z",
			},
		]);
		mocks.getCachedMe.mockResolvedValue({
			id: "user-admin",
			email: "admin@example.com",
			github_user_id: "u_a",
			is_internal: false,
			workspaces: [],
		});
		mocks.listMembers.mockResolvedValue([
			{ user_id: "user-admin", email: "admin@example.com", role: "admin" },
		]);

		render(<NotificationChannelsPanel workspaceId="ws-admin" />);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Disable" })).toBeTruthy();
		});
		expect(screen.getByRole("button", { name: "Send test" })).toBeTruthy();
		expect(screen.getByRole("button", { name: "Remove" })).toBeTruthy();
		expect(screen.getByRole("button", { name: "Add channel" })).toBeTruthy();
	});

	it("renders an error state when testNotificationChannel returns ok: false", async () => {
		mocks.listNotificationChannels.mockResolvedValue([
			{
				id: "ch-3",
				workspace_id: "ws-test-err",
				type: "slack",
				address: "https://hooks.slack.com/services/T0/B0/test",
				enabled: true,
				created_at: "2026-12-01T00:00:00Z",
			},
		]);
		mocks.getCachedMe.mockResolvedValue({
			id: "user-admin",
			email: "admin@example.com",
			github_user_id: "u_a",
			is_internal: false,
			workspaces: [],
		});
		mocks.listMembers.mockResolvedValue([
			{ user_id: "user-admin", email: "admin@example.com", role: "admin" },
		]);
		mocks.testNotificationChannel.mockResolvedValue({ ok: false, detail: "blocked" });

		render(<NotificationChannelsPanel workspaceId="ws-test-err" />);

		const sendBtn = await screen.findByRole("button", { name: "Send test" });
		fireEvent.click(sendBtn);

		await waitFor(() => {
			expect(screen.getByRole("alert").textContent).toContain("blocked");
		});
		expect(screen.queryByRole("status")).toBeNull();
		expect(mocks.toastError).toHaveBeenCalledWith("Test failed", "blocked");
	});
});
