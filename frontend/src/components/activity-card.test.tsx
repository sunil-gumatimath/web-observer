// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ActivityCard } from "./activity-card";
import { clearQueryCache } from "@/lib/query-cache";
import type { ChangeActivity, Monitor } from "@/lib/types";

const mocks = vi.hoisted(() => ({
	getChangeActivity: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
	api: {
		getChangeActivity: mocks.getChangeActivity,
	},
}));

vi.mock("next/link", () => ({
	default: ({ href, children, ...props }: { href: string; children: ReactNode }) => (
		<a href={href} {...props}>
			{children}
		</a>
	),
}));

function makeActivity(totalDays: number, recentCounts: number[], priorCount = 0): ChangeActivity {
	const base = new Date("2026-12-03T12:00:00Z");
	const half = Math.floor(totalDays / 2);
	const buckets: ChangeActivity["buckets"] = [];
	for (let i = totalDays - 1; i >= 0; i--) {
		const d = new Date(base.getTime() - i * 86_400_000);
		const date = d.toISOString().slice(0, 10);
		const idx = totalDays - 1 - i;
		if (idx < half) {
			const count = idx === 0 ? priorCount : 0;
			buckets.push({
				date,
				count,
				by_category: count > 0 ? { other: count } : {},
			});
		} else {
			const recentIdx = idx - half;
			const count = recentCounts[recentIdx] ?? 0;
			buckets.push({
				date,
				count,
				by_category: count > 0 ? { content: count } : {},
			});
		}
	}
	const counts = buckets.map((b) => b.count);
	const total = counts.reduce((a, b) => a + b, 0);
	const cats = Array.from(
		new Set(buckets.flatMap((b) => Object.keys(b.by_category ?? {}))),
	);
	return {
		days: totalDays,
		total,
		start_date: buckets[0]?.date ?? "2026-11-20",
		end_date: buckets[buckets.length - 1]?.date ?? "2026-12-03",
		counts,
		buckets,
		categories: cats,
	};
}

function makeMonitor(latestCreatedAt?: string): Monitor {
	return {
		id: "mon-1",
		workspace_id: "ws-1",
		name: "Pricing",
		url: "https://example.com/pricing",
		mode: "page_content",
		css_selector: null,
		schedule_interval_minutes: 60,
		timezone: "UTC",
		next_run_at: "2026-12-03T13:00:00Z",
		enabled: true,
		config_version: 1,
		js_required: false,
		latest_change: latestCreatedAt
			? {
					id: "chg-1",
					change_category: "pricing",
					ai_summary: "Updated",
					diff_summary: "1 change",
					is_read: false,
					is_noise: false,
					created_at: latestCreatedAt,
				}
			: null,
		created_at: "2026-11-01T00:00:00Z",
	};
}

describe("ActivityCard", () => {
	beforeEach(() => {
		clearQueryCache();
		mocks.getChangeActivity.mockReset();
	});

	afterEach(() => {
		cleanup();
	});

	it("forces a fresh fetch when refreshKey increments even within the 4s cache window", async () => {
		const initial = makeActivity(28, [1, 0, 0]);
		const updated = makeActivity(28, [1, 0, 2]);
		mocks.getChangeActivity
			.mockResolvedValueOnce(initial)
			.mockResolvedValueOnce(updated);

		const { rerender } = render(
			<ActivityCard workspaceId="ws-1" monitors={[]} refreshKey={0} />,
		);

		await waitFor(() => {
			expect(screen.getByText("1")).toBeTruthy();
		});
		expect(mocks.getChangeActivity).toHaveBeenCalledTimes(1);
		expect(mocks.getChangeActivity).toHaveBeenLastCalledWith("ws-1", { days: 28 });

		// Immediate refresh (< 4s) must bypass the cache and render the new count.
		rerender(<ActivityCard workspaceId="ws-1" monitors={[]} refreshKey={1} />);

		await waitFor(() => {
			expect(screen.getByText("3")).toBeTruthy();
		});
		expect(mocks.getChangeActivity).toHaveBeenCalledTimes(2);
	});

	it("refreshes the active 7D range when refreshKey increments", async () => {
		mocks.getChangeActivity
			.mockResolvedValueOnce(makeActivity(28, [1]))
			.mockResolvedValueOnce(makeActivity(14, [2]))
			.mockResolvedValueOnce(makeActivity(14, [4]));

		const { rerender } = render(
			<ActivityCard workspaceId="ws-1" monitors={[]} refreshKey={0} />,
		);

		await waitFor(() => expect(screen.getByText("1")).toBeTruthy());

		fireEvent.click(screen.getByRole("button", { name: "7D" }));
		await waitFor(() => expect(screen.getByText("2")).toBeTruthy());
		expect(mocks.getChangeActivity).toHaveBeenLastCalledWith("ws-1", { days: 14 });

		rerender(<ActivityCard workspaceId="ws-1" monitors={[]} refreshKey={1} />);
		await waitFor(() => expect(screen.getByText("4")).toBeTruthy());
		expect(mocks.getChangeActivity).toHaveBeenCalledTimes(3);
		expect(mocks.getChangeActivity).toHaveBeenLastCalledWith("ws-1", { days: 14 });
	});

	it("uses distinct colors for availability and content categories", async () => {
		const activity = makeActivity(28, [0]);
		const last = activity.buckets[activity.buckets.length - 1];
		last.count = 2;
		last.by_category = { availability: 1, content: 1 };
		activity.counts[activity.counts.length - 1] = 2;
		activity.total = 2;
		activity.categories = ["availability", "content"];
		mocks.getChangeActivity.mockResolvedValueOnce(activity);

		const { container } = render(
			<ActivityCard workspaceId="ws-1" monitors={[]} refreshKey={0} />,
		);

		await waitFor(() => {
			expect(screen.getByText(/availability · 1/)).toBeTruthy();
			expect(screen.getByText(/content · 1/)).toBeTruthy();
		});

		const availDot = screen.getByText(/availability · 1/).querySelector("span");
		const contentDot = screen.getByText(/content · 1/).querySelector("span");
		expect(availDot?.className).not.toBe(contentDot?.className);
		expect(container.querySelector(".bg-purple-400")).toBeTruthy();
	});

	it("falls back to monitor latest_change timestamps when the activity endpoint fails", async () => {
		mocks.getChangeActivity.mockRejectedValueOnce(new Error("Network down"));
		const recent = new Date(Date.now() - 3_600_000).toISOString();

		render(
			<ActivityCard workspaceId="ws-1" monitors={[makeMonitor(recent)]} refreshKey={0} />,
		);

		await waitFor(() => {
			expect(screen.getByText(/live breakdown unavailable/)).toBeTruthy();
		});
		expect(screen.getByText("1")).toBeTruthy();
	});
});
