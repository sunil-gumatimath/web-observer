"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import {
	Badge,
	Button,
	buttonClass,
	EmptyState,
	ErrorBox,
	Input,
	ModeBadge,
	PageHeader,
	SegmentedControl,
	Select,
} from "@/components/ui";
import { useToast } from "@/components/toasts";
import { ConfirmButton } from "@/components/confirm-dialog";
import { BrandLogo } from "@/components/brand-logo";
import { SkeletonTable } from "@/components/skeleton";
import { api } from "@/lib/api";
import { relativeTime } from "@/lib/format";
import { MONITOR_MODE_OPTIONS } from "@/lib/modes";
import type { Monitor, MonitorMode } from "@/lib/types";
import { ensureWorkspace } from "@/lib/workspace";
import { fetchCached, invalidateCachePrefix, readCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";
import { exportFileName, triggerBlobDownload } from "@/lib/download";
import { useAutoRefresh } from "@/lib/use-auto-refresh";

type StatusFilter = "all" | "active" | "paused";
type SortKey = "name" | "schedule";
type SortDir = "asc" | "desc";

const MODE_OPTIONS: Array<{ value: MonitorMode | "all"; label: string }> = [
	{ value: "all", label: "All modes" },
	...MONITOR_MODE_OPTIONS.map((o) => ({ value: o.value, label: o.label })),
];

/** Status dot: green = checking, red = recent check failures, grey = paused. */
function statusDot(m: Monitor): { cls: string; label: string } {
	if (!m.enabled) return { cls: "bg-[var(--ink-tertiary)]", label: "Paused" };
	if ((m.consecutive_failures ?? 0) > 0)
		return { cls: "bg-[var(--danger)]", label: `${m.consecutive_failures} recent check failures` };
	return { cls: "bg-[var(--semantic-success)]", label: "Active" };
}

function MonitorStatusDot({ monitor }: { monitor: Monitor }) {
	const s = statusDot(monitor);
	return (
		<span
			role="img"
			aria-label={s.label}
			title={s.label}
			className={`h-2.5 w-2.5 shrink-0 rounded-full ${s.cls}`}
		/>
	);
}

export default function MonitorsPage() {
	usePageTitle("Monitors");
	const router = useRouter();
	const toast = useToast();
	const initialWs = readCache<string>("activeWorkspaceId")?.data ?? "";
	const initialMonitors = initialWs
		? readCache<Monitor[]>(cacheKeys.monitors(initialWs))
		: undefined;
	const [monitors, setMonitors] = useState<Monitor[]>(initialMonitors?.data ?? []);
	const [error, setError] = useState<string | null>(null);
	const [loading, setLoading] = useState(!initialMonitors);
	const [selected, setSelected] = useState<Set<string>>(new Set());
	const [bulkBusy, setBulkBusy] = useState(false);
	const [query, setQuery] = useState("");
	const [modeFilter, setModeFilter] = useState<MonitorMode | "all">("all");
	const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
	const [sortKey, setSortKey] = useState<SortKey>("name");
	const [sortDir, setSortDir] = useState<SortDir>("asc");
	const [urlHydrated, setUrlHydrated] = useState(false);

	useEffect(() => {
		const params = new URLSearchParams(window.location.search);
		const rawStatus = params.get("status");
		const rawSortKey = params.get("sort");
		const rawSortDir = params.get("dir");
		const rawMode = params.get("mode");
		queueMicrotask(() => {
			const q = params.get("q");
			if (q) setQuery(q);
			if (rawMode && MONITOR_MODE_OPTIONS.some((o) => o.value === rawMode)) {
				setModeFilter(rawMode as MonitorMode);
			}
			if (rawStatus === "active" || rawStatus === "paused" || rawStatus === "all") {
				setStatusFilter(rawStatus);
			}
			if (rawSortKey === "name" || rawSortKey === "schedule") {
				setSortKey(rawSortKey);
			}
			if (rawSortDir === "desc") {
				setSortDir("desc");
			}
			setUrlHydrated(true);
		});
	}, []);

	useEffect(() => {
		if (!urlHydrated || typeof window === "undefined") return;
		const params = new URLSearchParams();
		if (query.trim()) params.set("q", query.trim());
		if (modeFilter !== "all") params.set("mode", modeFilter);
		if (statusFilter !== "all") params.set("status", statusFilter);
		if (sortKey !== "name") params.set("sort", sortKey);
		if (sortDir !== "asc") params.set("dir", sortDir);
		const qs = params.toString();
		window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`);
	}, [urlHydrated, query, modeFilter, statusFilter, sortKey, sortDir]);
	const [refreshTick, setRefreshTick] = useState(0);
	const [lastUpdated, setLastUpdated] = useState<Date | null>(
		initialMonitors ? new Date(initialMonitors.updatedAt) : null,
	);

	useEffect(() => {
		let cancelled = false;
		const force = refreshTick > 0;
		(async () => {
			try {
				const ws = await ensureWorkspace();
				const list = await fetchCached(
					cacheKeys.monitors(ws),
					() => api.listMonitors(ws),
					{ force, maxAgeMs: force ? 0 : 4_000 },
				);
				if (!cancelled) {
					setMonitors(list);
					const validIds = new Set(list.map((m) => m.id));
					setSelected((prev) => {
						if (prev.size === 0) return prev;
						let changed = false;
						const next = new Set<string>();
						for (const id of prev) {
							if (validIds.has(id)) next.add(id);
							else changed = true;
						}
						return changed ? next : prev;
					});
					setError(null);
					setLastUpdated(new Date());
				}
			} catch (e) {
				if (!cancelled)
					setError(e instanceof Error ? e.message : "Failed to load monitors");
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		return () => {
			cancelled = true;
		};
	}, [refreshTick]);

	// 15s cadence plus an immediate refresh when the tab regains visibility or
	// focus. The old flat 60s timer meant a completed check could sit invisible
	// for up to a minute, which reads to the user as "needs a reload".
	useAutoRefresh(() => setRefreshTick((n) => n + 1));

	const filtered = useMemo(() => {
		const q = query.trim().toLowerCase();
		const out = monitors.filter((m) => {
			if (modeFilter !== "all" && m.mode !== modeFilter) return false;
			if (statusFilter === "active" && !m.enabled) return false;
			if (statusFilter === "paused" && m.enabled) return false;
			if (
				q &&
				!m.name.toLowerCase().includes(q) &&
				!m.url.toLowerCase().includes(q)
			)
				return false;
			return true;
		});
		const dir = sortDir === "asc" ? 1 : -1;
		out.sort((a, b) => {
			if (sortKey === "schedule") {
				return (a.schedule_interval_minutes - b.schedule_interval_minutes) * dir;
			}
			return (
				a.name.localeCompare(b.name, undefined, { sensitivity: "base" }) * dir
			);
		});
		return out;
	}, [monitors, query, modeFilter, statusFilter, sortKey, sortDir]);

	if (loading) return <SkeletonTable rows={6} />;

	const toggle = (id: string) => {
		setSelected((prev) => {
			const next = new Set(prev);
			if (next.has(id)) next.delete(id);
			else next.add(id);
			return next;
		});
	};
	const toggleAllFiltered = () => {
		setSelected((prev) => {
			const next = new Set(prev);
			const everySelected =
				filtered.length > 0 && filtered.every((m) => next.has(m.id));
			if (everySelected) filtered.forEach((m) => next.delete(m.id));
			else filtered.forEach((m) => next.add(m.id));
			return next;
		});
	};
	const runBulk = async (action: string) => {
		if (selected.size === 0) return;
		setBulkBusy(true);
		try {
			const ws = await ensureWorkspace();
			await api.bulkAction(ws, { monitor_ids: Array.from(selected), action });
			invalidateCachePrefix(cacheKeys.usage(ws));
			invalidateCachePrefix(`alerts:${ws}:`);
			invalidateCachePrefix(cacheKeys.alertsSummary(ws));
			invalidateCachePrefix(`activity:${ws}:`);
			invalidateCachePrefix(`runLogs:${ws}:`);
			const list = await fetchCached(
				cacheKeys.monitors(ws),
				() => api.listMonitors(ws),
				{ force: true },
			);
			setMonitors(list);
			setSelected(new Set());
			toast.success(`Bulk ${action} complete`);
		} catch (e) {
			const message = e instanceof Error ? e.message : "Bulk action failed";
			setError(message);
			toast.error("Bulk action failed", message);
		} finally {
			setBulkBusy(false);
		}
	};
	const filtersActive =
		query.trim() !== "" || modeFilter !== "all" || statusFilter !== "all";
	const clearFilters = () => {
		setQuery("");
		setModeFilter("all");
		setStatusFilter("all");
		setSortKey("name");
		setSortDir("asc");
	};
	const toggleSort = (key: SortKey) => {
		if (sortKey === key) setSortDir((d) => (d === "asc" ? "desc" : "asc"));
		else {
			setSortKey(key);
			setSortDir("asc");
		}
	};
	const allFilteredSelected =
		filtered.length > 0 && filtered.every((m) => selected.has(m.id));

	return (
		<div>
			<PageHeader
				title="Monitors"
				description="All page checks in this workspace."
				actions={
					<div className="flex items-center gap-2">
						<Button
							type="button"
							variant="secondary"
							onClick={async () => {
								try {
									const ws = await ensureWorkspace();
									const blob = await api.exportMonitors(ws);
									triggerBlobDownload(
										blob,
										exportFileName("monitors", "csv"),
									);
								} catch (e) {
									toast.error(
										"Export failed",
										e instanceof Error ? e.message : "Could not export monitors",
									);
								}
							}}
						>
							Export CSV
						</Button>
						<Link href="/monitors/new" className={buttonClass()}>
							<svg
								className="h-4 w-4"
								fill="none"
								viewBox="0 0 24 24"
								stroke="currentColor"
								strokeWidth={2}
								aria-hidden="true"
							>
								<path
									strokeLinecap="round"
									strokeLinejoin="round"
									d="M12 4.5v15m7.5-7.5h-15"
								/>
							</svg>
							New monitor
						</Link>
					</div>
				}
			/>
			{error ? <ErrorBox message={error} /> : null}

			{selected.size > 0 && (
				<div className="mb-3 flex items-center gap-2 rounded-[8px] border border-[var(--hairline-strong)] bg-[var(--surface-2)] p-2 text-sm text-[var(--ink)]">
					<span>{selected.size} selected</span>
					<Button size="sm" variant="secondary" disabled={bulkBusy} onClick={() => runBulk("pause")}>Pause</Button>
					<Button size="sm" variant="secondary" disabled={bulkBusy} onClick={() => runBulk("resume")}>Resume</Button>
					<ConfirmButton
						size="sm"
						variant="danger"
						busy={bulkBusy}
						disabled={selected.size === 0}
						onConfirm={() => runBulk("delete")}
						title={`Delete ${selected.size} monitor${selected.size === 1 ? "" : "s"}?`}
						body="This permanently deletes the selected monitors and all of their check history and change events."
					>
						Delete
					</ConfirmButton>
					<Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>Clear</Button>
				</div>
			)}
			{monitors.length === 0 ? (
				error ? null : (
				<EmptyState
					title="No monitors"
					body="Create a monitor for a public URL or CSS selector section."
					action={
						<Link href="/monitors/new" className={buttonClass()}>
							Create monitor
						</Link>
					}
				/>
				)
			) : (
				<>
					<div className="mb-3 flex flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center">
						<Input
							type="search"
							placeholder="Search name or URL"
							aria-label="Search monitors"
							value={query}
							onChange={(e) => setQuery(e.target.value)}
							className="sm:max-w-xs"
						/>
						<Select
							aria-label="Filter by mode"
							value={modeFilter}
							onChange={(e) =>
								setModeFilter(e.target.value as MonitorMode | "all")
							}
							className="sm:w-auto"
						>
							{MODE_OPTIONS.map((o) => (
								<option key={o.value} value={o.value}>
									{o.label}
								</option>
							))}
						</Select>
						<SegmentedControl<StatusFilter>
							ariaLabel="Filter by status"
							value={statusFilter}
							onChange={setStatusFilter}
							options={[
								{ value: "all", label: "All" },
								{ value: "active", label: "Active" },
								{ value: "paused", label: "Paused" },
							]}
						/>
						<div className="flex items-center gap-2 text-sm text-[var(--muted)] sm:ml-auto">
							<span aria-live="polite">
								{filtered.length} of {monitors.length} monitor
								{monitors.length === 1 ? "" : "s"}
							</span>
							{lastUpdated ? (
								<span title={lastUpdated.toLocaleString()}>
									· updated {relativeTime(lastUpdated.toISOString())}
								</span>
							) : null}
							<Button
								type="button"
								size="sm"
								variant="ghost"
								onClick={() => setRefreshTick((n) => n + 1)}
							>
								Refresh
							</Button>
							{filtersActive && (
								<Button
									type="button"
									size="sm"
									variant="ghost"
									onClick={clearFilters}
								>
									Clear
								</Button>
							)}
						</div>
					</div>
					{filtered.length === 0 ? (
						<EmptyState
							title="No monitors match"
							body="Try a different search term or clear the filters."
							action={
								<Button type="button" variant="secondary" onClick={clearFilters}>
									Clear filters
								</Button>
							}
						/>
					) : (
						<>
							{/* Desktop table */}
							<div className="hidden md:block">
								<div className="surface overflow-hidden">
									<div className="overflow-x-auto">
										<table className="w-full text-left text-sm">
											<thead>
												<tr className="border-b border-[var(--hairline)] bg-[var(--surface-1)]">
													<th className="px-2 py-3">
														<input
															type="checkbox"
															aria-label="Select all monitors"
															checked={allFilteredSelected}
															onChange={toggleAllFiltered}
														/>
													</th>
													<th className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--muted)]">
														<button
															type="button"
															onClick={() => toggleSort("name")}
															aria-label={`Sort by name (${sortKey === "name" && sortDir === "asc" ? "descending" : "ascending"})`}
															className="uppercase tracking-[0.12em] hover:text-[var(--ink)]"
														>
															Name
															<span aria-hidden="true">
																{sortKey === "name" ? (sortDir === "asc" ? " ↑" : " ↓") : ""}
															</span>
														</button>
													</th>
													<th className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--muted)]">
														URL
													</th>
													<th className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--muted)]">
														Mode
													</th>
													<th className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--muted)]">
														<button
															type="button"
															onClick={() => toggleSort("schedule")}
															aria-label={`Sort by schedule (${sortKey === "schedule" && sortDir === "asc" ? "descending" : "ascending"})`}
															className="uppercase tracking-[0.12em] hover:text-[var(--ink)]"
														>
															Schedule
															<span aria-hidden="true">
																{sortKey === "schedule" ? (sortDir === "asc" ? " ↑" : " ↓") : ""}
															</span>
														</button>
													</th>
													<th className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--muted)]">
														Status
													</th>
												</tr>
											</thead>
											<tbody className="divide-y divide-[var(--border)]">
												{filtered.map((m) => (
													<tr
														key={m.id}
														tabIndex={0}
														style={{ contentVisibility: "auto", containIntrinsicSize: "0 56px" }}
														className="cursor-pointer transition hover:bg-[var(--surface-2)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-[var(--ring-focus)]"
														onMouseEnter={() => router.prefetch(`/monitors/${m.id}`)}
														onClick={(e) => {
															if (
																e.metaKey ||
																e.ctrlKey ||
																e.shiftKey ||
																e.altKey ||
																e.button !== 0
															) {
																return;
															}
															if ((e.target as Element | null)?.closest("a,button,input")) {
																return;
															}
															router.push(`/monitors/${m.id}`);
														}}
														onKeyDown={(e) => {
															if (e.target !== e.currentTarget) return;
															if (e.key === "Enter" || e.key === " ") {
																e.preventDefault();
																router.push(`/monitors/${m.id}`);
															}
														}}
													>
														<td className="px-2 py-3.5" onClick={(e) => e.stopPropagation()}>
															<input
																type="checkbox"
																aria-label={`Select ${m.name}`}
																checked={selected.has(m.id)}
																onChange={() => toggle(m.id)}
															/>
														</td>
														<td className="px-4 py-3.5">
															<div className="flex items-center gap-2.5">
																<MonitorStatusDot monitor={m} />
																<BrandLogo brand={m.brand} name={m.name} domain={m.url} size={24} />
																<Link
																	href={`/monitors/${m.id}`}
																	className="font-medium text-[var(--ink)] hover:text-[var(--primary-hover)]"
																>
																	{m.name}
																</Link>
																{m.latest_change && !m.latest_change.is_read ? (
																	<Badge tone="info">new</Badge>
																) : null}
															</div>
														</td>
														<td className="max-w-xs truncate px-4 py-3.5 text-[var(--ink-subtle)]">
															{m.url}
														</td>
														<td className="px-4 py-3.5">
															<ModeBadge mode={m.mode} />
														</td>
														<td className="px-4 py-3.5 tabular-nums text-[var(--ink-subtle)]">
															every {m.schedule_interval_minutes}m
														</td>
														<td className="px-4 py-3.5">
															<Badge tone={m.enabled ? "success" : "warn"}>
																{m.enabled ? "active" : "paused"}
															</Badge>
														</td>
													</tr>
												))}
											</tbody>
										</table>
									</div>
								</div>
							</div>

							{/* Mobile cards */}
							<div className="space-y-2 md:hidden">
								{filtered.map((m) => (
									<div
										key={m.id}
										style={{ contentVisibility: "auto", containIntrinsicSize: "0 96px" }}
										className="glass-card relative !p-4 transition hover:border-[var(--hairline-strong)] hover:bg-[var(--surface-2)]"
									>
										<div className="flex items-start justify-between gap-2">
											<div className="flex items-center gap-2.5 min-w-0">
												<span className="relative z-10">
													<input
														type="checkbox"
														aria-label={`Select ${m.name}`}
														checked={selected.has(m.id)}
														onChange={() => toggle(m.id)}
													/>
												</span>
												<MonitorStatusDot monitor={m} />
												<BrandLogo brand={m.brand} name={m.name} domain={m.url} size={24} />
												<Link
													href={`/monitors/${m.id}`}
													className="truncate font-medium text-[var(--fg)] hover:text-[var(--primary-hover)] after:absolute after:inset-0"
												>
													{m.name}
												</Link>
												{m.latest_change && !m.latest_change.is_read ? (
													<Badge tone="info">new</Badge>
												) : null}
											</div>
											<Badge tone={m.enabled ? "success" : "warn"}>
												{m.enabled ? "active" : "paused"}
											</Badge>
										</div>
										<p className="mt-1 truncate text-xs text-[var(--ink-subtle)]">
											{m.url}
										</p>
										<div className="mt-3 flex flex-wrap gap-2">
											<ModeBadge mode={m.mode} />
											<Badge tone="neutral">{m.schedule_interval_minutes}m</Badge>
										</div>
									</div>
								))}
							</div>
						</>
					)}
				</>
			)}
		</div>
	);
}
