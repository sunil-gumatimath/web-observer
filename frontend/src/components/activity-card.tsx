"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Card } from "@/components/ui";
import { api } from "@/lib/api";
import { fetchCached, readCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import {
	activityFromServer,
	categoryTotals,
	fallbackView,
	peakDay,
	previousWindowTotal,
	trendPct,
} from "@/lib/activity";
import type { ChangeActivity, Monitor } from "@/lib/types";

const RANGES = [7, 14, 30] as const;
type Range = (typeof RANGES)[number];

const CATEGORY_STYLES: Record<string, string> = {
	pricing: "bg-[var(--semantic-success)]",
	availability: "bg-[var(--primary)]",
	legal: "bg-[var(--warning)]",
	content: "bg-purple-400",
	design: "bg-pink-500",
	api: "bg-indigo-500",
	security: "bg-[var(--danger)]",
	other: "bg-[var(--ink-subtle)]",
	uncategorized: "bg-[var(--hairline-tertiary)]",
};

function categoryClass(cat: string): string {
	return CATEGORY_STYLES[cat] ?? "bg-[var(--ink-subtle)]";
}

function tooltipFor(dayLabel: string, total: number, byCategory: Record<string, number>): string {
	const head = `${dayLabel}: ${total} change${total === 1 ? "" : "s"}`;
	const cats = Object.keys(byCategory);
	if (cats.length === 0) return head;
	const detail = Object.entries(byCategory)
		.sort((a, b) => b[1] - a[1])
		.map(([cat, count]) => `${cat} ${count}`)
		.join(", ");
	return `${head} (${detail})`;
}

export function ActivityCard({
	workspaceId,
	monitors,
	refreshKey = 0,
}: {
	workspaceId: string;
	monitors: Monitor[];
	refreshKey?: number;
}) {
	const [range, setRange] = useState<Range>(14);
	const activeKey = workspaceId ? cacheKeys.activity(workspaceId, range) : "";
	const initialEntry = activeKey ? readCache<ChangeActivity>(activeKey) : undefined;
	const [respState, setRespState] = useState<{ key: string; data: ChangeActivity } | null>(
		initialEntry ? { key: activeKey, data: initialEntry.data } : null,
	);
	const [loading, setLoading] = useState(Boolean(workspaceId && !initialEntry));
	const prevRefreshKeyRef = useRef(refreshKey);

	useEffect(() => {
		const isRefresh = prevRefreshKeyRef.current !== refreshKey;
		prevRefreshKeyRef.current = refreshKey;
		if (!workspaceId || !activeKey) return;
		let cancelled = false;
		const cached = readCache<ChangeActivity>(activeKey);
		// Fetch a double window so the card can trend against the prior period.
		fetchCached(
			activeKey,
			() => api.getChangeActivity(workspaceId, { days: range * 2 }),
			isRefresh ? { force: true, maxAgeMs: 0 } : { maxAgeMs: 4_000 },
		)
			.then((r) => {
				if (!cancelled) setRespState({ key: activeKey, data: r });
			})
			.catch(() => {
				if (!cancelled && !cached) {
					setRespState((prev) => (prev?.key === activeKey ? null : prev));
				}
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [workspaceId, range, activeKey, refreshKey]);

	const cachedForActive = activeKey ? readCache<ChangeActivity>(activeKey)?.data ?? null : null;
	const resp = respState?.key === activeKey ? respState.data : cachedForActive;

	const view = resp ? activityFromServer(resp, range) : fallbackView(monitors, new Date(), range);
	const prev = resp ? previousWindowTotal(resp, range) : null;
	const pct = trendPct(view.total, prev);
	const peak = peakDay(view);
	const cats = categoryTotals(view);
	const max = Math.max(1, ...view.days.map((d) => d.total));
	const avg = view.total / range;
	const first = view.days[0];
	const last = view.days[view.days.length - 1];

	return (
		<Card className="mb-8">
			<div className="flex flex-wrap items-start justify-between gap-4">
				<div>
					<p className="section-label">Change activity</p>
					<p className="mt-1 text-sm text-[var(--muted)]">
						{view.total === 0 ? (
							`No changes detected in the last ${range} days.`
						) : (
							<>
								<span className="text-lg font-semibold tabular-nums text-[var(--fg)]">{view.total}</span>{" "}
								change{view.total === 1 ? "" : "s"} in the last {range} days
								{pct !== null ? (
									<span
										className={`ml-2 text-xs font-medium tabular-nums ${pct >= 0 ? "text-[var(--semantic-success)]" : "text-[var(--danger)]"}`}
									>
										{pct >= 0 ? "+" : ""}
										{pct}% vs prior {range}d
									</span>
								) : null}
							</>
						)}
					</p>
					{view.total > 0 ? (
						<p className="mt-0.5 text-xs tabular-nums text-[var(--muted)]">
							≈{avg < 10 && avg !== Math.round(avg) ? avg.toFixed(1) : Math.round(avg)}/day
							{peak ? ` · peak ${peak.label} (${peak.total})` : ""}
							{!view.fromServer ? " · live breakdown unavailable" : ""}
						</p>
					) : null}
				</div>
				<div
					className="flex items-center gap-1 rounded-[6px] border border-[var(--hairline)] bg-[var(--canvas)] p-0.5"
					role="group"
					aria-label="Activity range"
				>
					{RANGES.map((r) => (
						<button
							key={r}
							type="button"
							aria-pressed={range === r}
							onClick={() => {
								if (r === range) return;
								setRange(r);
								const nextKey = workspaceId ? cacheKeys.activity(workspaceId, r) : "";
								if (nextKey && !readCache<ChangeActivity>(nextKey)) {
									setLoading(true);
								}
							}}
							className={`rounded-[4px] px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)] ${
								range === r
									? "bg-[var(--surface-2)] text-[var(--fg)] border border-[var(--hairline-strong)]"
									: "text-[var(--muted)] hover:text-[var(--fg)]"
							}`}
						>
							{r}D
						</button>
					))}
				</div>
			</div>

			<div className="mt-4">
				<div
					className={`flex items-end gap-1 ${loading ? "opacity-60" : ""}`}
					role="group"
					aria-label={`Changes per day, last ${range} days`}
				>
					{view.days.map((d) => {
						const segs = Object.entries(d.byCategory).sort((a, b) => b[1] - a[1]);
						const isPeak = peak !== null && d.date === peak.date;
						return (
							<div
								key={d.date}
								tabIndex={0}
								role="img"
								aria-label={tooltipFor(d.label, d.total, d.byCategory)}
								title={tooltipFor(d.label, d.total, d.byCategory)}
								className={`flex-1 overflow-hidden rounded-sm transition-opacity focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)] ${
									isPeak ? "ring-1 ring-[var(--primary)] ring-offset-1 ring-offset-transparent" : ""
								}`}
								style={{ height: `${8 + (d.total / max) * 56}px`, minWidth: 3 }}
							>
								{d.total === 0 ? (
									<div className="h-full w-full bg-[var(--surface-2)] opacity-40" />
								) : segs.length > 0 ? (
									<div className="flex h-full w-full flex-col justify-end">
										{segs.map(([cat, count]) => (
											<div
												key={cat}
												className={`${categoryClass(cat)} w-full`}
												style={{ height: `${(count / d.total) * 100}%`, minHeight: count > 0 ? 2 : 0 }}
											/>
										))}
									</div>
								) : (
									<div className="h-full w-full bg-[var(--primary)] hover:opacity-80" />
								)}
							</div>
						);
					})}
				</div>
				<div className="mt-1.5 flex items-center justify-between text-[10px] text-[var(--muted)]">
					<span>
						{first?.label} – {last?.label}
					</span>
					<Link href="/alerts" className="font-medium text-[var(--primary)] hover:opacity-80">
						View alerts →
					</Link>
				</div>
				{cats.length > 0 ? (
					<div className="mt-2 flex flex-wrap gap-x-3 gap-y-1">
						{cats.map(({ category, count }) => (
							<span
								key={category}
								className="inline-flex items-center gap-1.5 text-[11px] text-[var(--muted)]"
							>
								<span className={`h-2 w-2 rounded-full ${categoryClass(category)}`} aria-hidden />
								{category} · {count}
							</span>
						))}
					</div>
				) : null}
			</div>
		</Card>
	);
}
