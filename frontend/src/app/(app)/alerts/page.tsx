"use client";

import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import {
	Badge,
	Button,
	buttonClass,
	Card,
	CategoryBadge,
	EmptyState,
	ErrorBox,
	ImpactBadge,
	Input,
	PageHeader,
	SegmentedControl,
	Select,
	Spinner,
	parseImpact,
} from "@/components/ui";
import { BrandLogo } from "@/components/brand-logo";
import { GithubDiff } from "@/components/github-diff";
import { VisualDiff } from "@/components/visual-diff";
import { useToast } from "@/components/toasts";
import { api, screenshotUrl } from "@/lib/api";
import { relativeTime } from "@/lib/format";
import { LIST_DIFF_MODES } from "@/lib/modes";
import type { AlertInboxItem, AlertsSummary, ChangeEventDetail, Monitor, MonitorMode } from "@/lib/types";
import { usePageTitle } from "@/lib/use-page-title";
import { getClerkUserId } from "@/lib/auth-token";
import { config } from "@/lib/config";
import { ensureWorkspace, invalidateWorkspace } from "@/lib/workspace";
import { fetchCached, invalidateCachePrefix, readCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { useAutoRefresh } from "@/lib/use-auto-refresh";
import {
  alertTabTotal,
  canLoadMoreAlerts,
  nextAlertLimit,
} from "@/lib/alerts-pagination";
import { exportFileName, triggerBlobDownload } from "@/lib/download";
import { composeHeadline, parseSummaryParts } from "@/lib/summary";

type Filter = "all" | "unread" | "noise";
type ImpactFilter = "all" | "high" | "medium" | "low";

const PAGE_SIZE = 100;

/** Normalized impact level: critical folds into high. Null when unknown. */
function impactLevel(a: AlertInboxItem): ImpactFilter | null {
	const raw = (a.impact ?? parseImpact(a.ai_summary) ?? "").toLowerCase();
	if (!raw) return null;
	if (raw === "critical") return "high";
	if (raw === "high" || raw === "medium" || raw === "low") return raw;
	return null;
}

/** Filter raw alerts for the active tab. */
function filterAlertsForTab(list: AlertInboxItem[], f: Filter): AlertInboxItem[] {
	if (f === "noise") return list.filter((a) => a.is_noise);
	if (f === "all") return list.filter((a) => !a.is_noise);
	return list;
}

function alertCacheKey(ws: string, f: Filter, lim: number): string {
	if (f === "unread") return cacheKeys.alertsUnread(ws, lim);
	if (f === "noise") return cacheKeys.alertsNoise(ws, lim);
	return cacheKeys.alertsSignal(ws, lim);
}

async function fetchAlertsTabData(ws: string, f: Filter, lim: number, force = false) {
	const opts = { force, maxAgeMs: force ? 0 : 4_000 };
	const listKey = alertCacheKey(ws, f, lim);
	const [rawList, sum, mons] = await Promise.all([
		fetchCached(
			listKey,
			() =>
				api.listAlerts(ws, {
					unread_only: f === "unread",
					include_noise: f === "noise",
					limit: lim,
				}),
			opts,
		),
		fetchCached(cacheKeys.alertsSummary(ws), () => api.alertsSummary(ws), opts),
		fetchCached(
			cacheKeys.monitors(ws),
			() => api.listMonitors(ws),
			{ force, maxAgeMs: force ? 0 : 15_000 },
		).catch(() => []),
	]);
	return {
		items: filterAlertsForTab(rawList, f),
		sum,
		mons,
	};
}

export default function AlertsPage() {
	usePageTitle("Alerts");
	const currentAuthUid = config.clerkEnabled ? getClerkUserId() : null;
	const rawInitialWs = readCache<string>("activeWorkspaceId")?.data ?? null;
	const cachedWsUid = readCache<string | null>("activeWorkspaceUid")?.data ?? null;
	const identityChanged = Boolean(
		config.clerkEnabled &&
			rawInitialWs &&
			currentAuthUid !== null &&
			cachedWsUid !== currentAuthUid,
	);
	const initialWs = identityChanged ? null : rawInitialWs;
	const initialParams = typeof window !== "undefined" ? new URLSearchParams(window.location.search) : null;
	const rawFilter = initialParams?.get("tab");
	const initialFilter: Filter =
		rawFilter === "unread" || rawFilter === "noise" || rawFilter === "all"
			? rawFilter
			: "all";
	const initialRawAlerts = initialWs
		? readCache<AlertInboxItem[]>(alertCacheKey(initialWs, initialFilter, PAGE_SIZE))
		: undefined;
	const initialSummary = initialWs
		? readCache<AlertsSummary | null>(cacheKeys.alertsSummary(initialWs))?.data ?? null
		: null;
	const initialMonitors = initialWs
		? readCache<Monitor[]>(cacheKeys.monitors(initialWs))?.data
		: undefined;

	const rawImpact = initialParams?.get("impact");
	const initialImpact: ImpactFilter =
		rawImpact === "high" || rawImpact === "medium" || rawImpact === "low" || rawImpact === "all"
			? rawImpact
			: "all";

	const [workspaceId, setWorkspaceId] = useState<string | null>(initialWs);
	const [alerts, setAlerts] = useState<AlertInboxItem[]>(
		initialRawAlerts ? filterAlertsForTab(initialRawAlerts.data, initialFilter) : [],
	);
	const [monitors, setMonitors] = useState<Monitor[]>(initialMonitors ?? []);
	const [summary, setSummary] = useState<AlertsSummary | null>(initialSummary);
	const [filter, setFilter] = useState<Filter>(initialFilter);
	const [query, setQuery] = useState(() => initialParams?.get("q") ?? "");
	const [monitorFilter, setMonitorFilter] = useState<string>(() => initialParams?.get("monitor") ?? "all");
	const [impactFilter, setImpactFilter] = useState<ImpactFilter>(initialImpact);
	const [dateFrom, setDateFrom] = useState(() => initialParams?.get("from") ?? "");
	const [dateTo, setDateTo] = useState(() => initialParams?.get("to") ?? "");

	useEffect(() => {
		if (typeof window === "undefined") return;
		const params = new URLSearchParams();
		if (filter !== "all") params.set("tab", filter);
		if (query.trim()) params.set("q", query.trim());
		if (monitorFilter !== "all") params.set("monitor", monitorFilter);
		if (impactFilter !== "all") params.set("impact", impactFilter);
		if (dateFrom) params.set("from", dateFrom);
		if (dateTo) params.set("to", dateTo);
		const qs = params.toString();
		const nextUrl = `${window.location.pathname}${qs ? `?${qs}` : ""}`;
		window.history.replaceState(null, "", nextUrl);
	}, [filter, query, monitorFilter, impactFilter, dateFrom, dateTo]);
	const [error, setError] = useState<string | null>(null);
	const [loading, setLoading] = useState(!initialRawAlerts);
	const [busy, setBusy] = useState(false);
	const [limit, setLimit] = useState(PAGE_SIZE);
	const [exporting, setExporting] = useState(false);
	const [refreshTick, setRefreshTick] = useState(0);
	const [lastUpdated, setLastUpdated] = useState<Date | null>(
		initialRawAlerts ? new Date(initialRawAlerts.updatedAt) : null,
	);
	const activeWsRef = useRef<string | null>(initialWs);
	const alertsRef = useRef<AlertInboxItem[]>(alerts);
	const alertStateRef = useRef<Map<string, { is_read?: boolean; is_noise?: boolean }>>(new Map());
	const alertOpQueuesRef = useRef<Map<string, Promise<void>>>(new Map());

	function setAlertsSync(
		updater: AlertInboxItem[] | ((prev: AlertInboxItem[]) => AlertInboxItem[]),
	) {
		const next = typeof updater === "function" ? updater(alertsRef.current) : updater;
		alertsRef.current = next;
		for (const item of next) {
			alertStateRef.current.set(item.id, {
				is_read: item.is_read,
				is_noise: item.is_noise,
			});
		}
		setAlerts(next);
	}

	function serializeAlertOp(alertId: string, op: () => Promise<void>): Promise<void> {
		const prev = alertOpQueuesRef.current.get(alertId) ?? Promise.resolve();
		const run = prev.catch(() => undefined).then(op);
		const tail = run.finally(() => {
			if (alertOpQueuesRef.current.get(alertId) === tail) {
				alertOpQueuesRef.current.delete(alertId);
			}
		});
		alertOpQueuesRef.current.set(alertId, tail);
		return run;
	}

	// Cache of fetched diff details for inline expansion
	const [expandedDiffs, setExpandedDiffs] = useState<Record<string, ChangeEventDetail>>({});
	const [loadingDiffs, setLoadingDiffs] = useState<Record<string, boolean>>({});

	async function load(ws: string, f: Filter, lim: number, force = false) {
		const { items, sum, mons } = await fetchAlertsTabData(ws, f, lim, force);
		setAlertsSync(items);
		setSummary(sum);
		setMonitors(mons);
	}

	useEffect(() => {
		let cancelled = false;
		const force = refreshTick > 0;
		(async () => {
			try {
				if (identityChanged) {
					invalidateWorkspace();
				}
				const ws = await ensureWorkspace();
				if (cancelled) return;
				if (activeWsRef.current !== null && activeWsRef.current !== ws) {
					// Reset mounted state from any previous workspace/user before loading.
					alertStateRef.current.clear();
					alertOpQueuesRef.current.clear();
					setAlertsSync([]);
					setSummary(null);
					setMonitors([]);
					setExpandedDiffs({});
					setLoadingDiffs({});
					setError(null);
					setLastUpdated(null);
					setLoading(true);
				}
				activeWsRef.current = ws;
				setWorkspaceId(ws);
				const { items, sum, mons } = await fetchAlertsTabData(ws, filter, limit, force);
				if (cancelled) return;
				setAlertsSync(items);
				setSummary(sum);
				setMonitors(mons);
				setLastUpdated(new Date());
			} catch (e) {
				if (!cancelled)
					setError(e instanceof Error ? e.message : "Failed to load alerts");
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		return () => {
			cancelled = true;
		};
	}, [filter, identityChanged, limit, refreshTick]);

	// 15s cadence plus an immediate refresh on tab focus/visibility; the old
	// flat 60s timer left new alerts invisible for up to a minute.
	useAutoRefresh(() => setRefreshTick((n) => n + 1));

	// Distinct monitors in the workspace + inbox, for the monitor filter dropdown.
	const monitorOptions = useMemo(() => {
		const counts = new Map<string, number>();
		for (const a of alerts) {
			counts.set(a.monitor_id, (counts.get(a.monitor_id) ?? 0) + 1);
		}
		const seen = new Map<string, { id: string; name: string; count: number }>();
		for (const m of monitors) {
			seen.set(m.id, { id: m.id, name: m.name, count: counts.get(m.id) ?? 0 });
		}
		for (const a of alerts) {
			if (!seen.has(a.monitor_id)) {
				seen.set(a.monitor_id, {
					id: a.monitor_id,
					name: a.monitor_name,
					count: counts.get(a.monitor_id) ?? 1,
				});
			}
		}
		return [...seen.values()].sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
	}, [alerts, monitors]);

	// Client-side search + filters applied on top of the fetched inbox.
	const visibleAlerts = useMemo(() => {
		const q = query.trim().toLowerCase();
		const fromMs = dateFrom ? new Date(`${dateFrom}T00:00:00`).getTime() : null;
		const toMs = dateTo ? new Date(`${dateTo}T23:59:59.999`).getTime() : null;
		return alerts.filter((a) => {
			if (monitorFilter !== "all" && a.monitor_id !== monitorFilter)
				return false;
			if (impactFilter !== "all" && impactLevel(a) !== impactFilter)
				return false;
			const ts = new Date(a.created_at).getTime();
			if (fromMs != null && ts < fromMs) return false;
			if (toMs != null && ts > toMs) return false;
			if (q) {
				const haystack = [
					a.monitor_name,
					a.monitor_url,
					a.ai_summary,
					a.diff_summary,
					a.change_category,
				]
					.filter(Boolean)
					.join(" ")
					.toLowerCase();
				if (!haystack.includes(q)) return false;
			}
			return true;
		});
	}, [alerts, query, monitorFilter, impactFilter, dateFrom, dateTo]);
	const toast = useToast();

	async function markRead(alert: AlertInboxItem, isRead = true) {
		if (!workspaceId) return;
		await serializeAlertOp(alert.id, async () => {
			const current = alertsRef.current.find((a) => a.id === alert.id) ?? alert;
			const prev = alertsRef.current;
			const prevSummary = summary;
			const delta = current.is_read === isRead ? 0 : isRead ? -1 : 1;
			setAlertsSync((list) => list.map((a) => (a.id === alert.id ? { ...a, is_read: isRead } : a)));
			if (delta !== 0 && !current.is_noise) {
				setSummary((s) => (s ? { ...s, unread: Math.max(0, s.unread + delta) } : s));
			}
			setError(null);
			try {
				await api.markChangeRead(workspaceId, alert.id, isRead);
				invalidateCachePrefix(`alerts:${workspaceId}:`);
				invalidateCachePrefix(`alertsSummary:${workspaceId}`);
				toast.success(isRead ? "Marked as read" : "Marked as unread", alert.monitor_name);
			} catch (e) {
				setAlertsSync(prev);
				setSummary(prevSummary);
				const msg = e instanceof Error ? e.message : "Failed to update read state";
				setError(msg);
				toast.error("Could not update alert", msg);
			}
		});
	}

	async function markAllRead() {
		if (!workspaceId) return;
		const prev = alertsRef.current;
		const prevSummary = summary;
		setAlertsSync((list) => list.map((a) => ({ ...a, is_read: true })));
		setBusy(true);
		setError(null);
		try {
			const sum = await api.markAllAlertsRead(workspaceId);
			setSummary(sum);
			invalidateCachePrefix(`alerts:${workspaceId}:`);
			invalidateCachePrefix(cacheKeys.alertsSummary(workspaceId));
			await load(workspaceId, filter, limit, true);
			toast.success("Inbox cleared", "All alerts marked as read.");
		} catch (e) {
			setAlertsSync(prev);
			if (prevSummary) setSummary(prevSummary);
			const msg = e instanceof Error ? e.message : "Failed to mark all read";
			setError(msg);
			toast.error("Could not mark all read", msg);
		} finally {
			setBusy(false);
		}
	}

	async function toggleNoise(alert: AlertInboxItem) {
		if (!workspaceId) return;
		await serializeAlertOp(alert.id, async () => {
			const current = alertsRef.current.find((a) => a.id === alert.id) ?? alert;
			const prev = alertsRef.current;
			const nextNoise = !current.is_noise;
			setAlertsSync((list) =>
				list.map((a) => (a.id === alert.id ? { ...a, is_noise: nextNoise } : a)),
			);
			setError(null);
			try {
				await api.markChangeNoise(workspaceId, alert.id, nextNoise);
				toast.success(nextNoise ? "Moved to noise" : "Restored to signal", alert.monitor_name);
				invalidateCachePrefix(`alerts:${workspaceId}:`);
				invalidateCachePrefix(cacheKeys.alertsSummary(workspaceId));
				invalidateCachePrefix(`activity:${workspaceId}:`);
				await load(workspaceId, filter, limit, true);
			} catch (e) {
				setAlertsSync(prev);
				const msg = e instanceof Error ? e.message : "Failed to update noise";
				setError(msg);
				toast.error("Could not update alert", msg);
			}
		});
	}

	async function toggleInlineDiff(alert: AlertInboxItem) {
		if (!workspaceId) return;
		if (expandedDiffs[alert.id]) {
			// Collapse
			setExpandedDiffs((prev) => {
				const next = { ...prev };
				delete next[alert.id];
				return next;
			});
			return;
		}

		// Expand & load
		setLoadingDiffs((prev) => ({ ...prev, [alert.id]: true }));
		try {
			const detail = await api.getChange(workspaceId, alert.id);
			if (activeWsRef.current !== workspaceId) return;
			setExpandedDiffs((prev) => ({ ...prev, [alert.id]: detail }));
			await serializeAlertOp(alert.id, async () => {
				if (activeWsRef.current !== workspaceId) return;
				const current = alertsRef.current.find((a) => a.id === alert.id);
				const tracked = alertStateRef.current.get(alert.id);
				const alreadyRead = current?.is_read ?? tracked?.is_read ?? detail.is_read ?? alert.is_read;
				const isNoise = current?.is_noise ?? tracked?.is_noise ?? detail.is_noise ?? alert.is_noise;
				if (!alreadyRead) {
					// Silent auto-read on expand — no toast, revert silently on failure.
					setAlertsSync((list) =>
						list.map((a) => (a.id === alert.id ? { ...a, is_read: true } : a)),
					);
					alertStateRef.current.set(alert.id, { is_read: true, is_noise: isNoise });
					if (!isNoise) {
						setSummary((prev) =>
							prev ? { ...prev, unread: Math.max(0, prev.unread - 1) } : prev,
						);
					}
					try {
						await api.markChangeRead(workspaceId, alert.id, true);
						invalidateCachePrefix(`alerts:${workspaceId}:`);
						invalidateCachePrefix(cacheKeys.alertsSummary(workspaceId));
					} catch {
						setAlertsSync((list) =>
							list.map((a) => (a.id === alert.id ? { ...a, is_read: false } : a)),
						);
						alertStateRef.current.set(alert.id, { is_read: false, is_noise: isNoise });
						if (!isNoise) {
							setSummary((prev) => (prev ? { ...prev, unread: prev.unread + 1 } : prev));
						}
					}
				}
			});
		} catch (e) {
			setError(e instanceof Error ? e.message : "Failed to load diff");
		} finally {
			setLoadingDiffs((prev) => ({ ...prev, [alert.id]: false }));
		}
	}

	const signalCount = summary ? summary.total - summary.noise : 0;
	// Gate "Load more" on the tab's unfiltered total, not on the length of the
	// filtered page (noise/search/monitor/impact/date can hide most of it).
	const tabTotal = alertTabTotal(summary, filter);
	const showLoadMore = canLoadMoreAlerts(limit, tabTotal);

	async function exportChanges() {
		if (!workspaceId || exporting) return;
		setExporting(true);
		setError(null);
		try {
			const blob = await api.exportChanges(workspaceId);
			triggerBlobDownload(blob, exportFileName("changes", "json"));
		} catch (e) {
			const message = e instanceof Error ? e.message : "Failed to export changes";
			setError(message);
			toast.error("Could not export changes", message);
		} finally {
			setExporting(false);
		}
	}

	if (loading) return <Spinner />;

	return (
		<div>
			<PageHeader
				title="Alerts"
				description="Every detected change across your monitors — summarized by AI and triaged against your watch notes."
				actions={
					<div className="flex items-center gap-2">
						<Button
							type="button"
							variant="secondary"
							disabled={exporting || !workspaceId}
							onClick={exportChanges}
						>
							{exporting ? "Exporting…" : "Export JSON"}
						</Button>
						<Button
							type="button"
							variant="secondary"
							disabled={busy || !summary?.unread}
							onClick={markAllRead}
						>
							Mark all read
							{summary && summary.unread > 0 ? ` (${summary.unread})` : ""}
						</Button>
					</div>
				}
			/>
			{error ? <ErrorBox message={error} /> : null}

			{/* Filter Tabs */}
			<div className="mb-6">
				<SegmentedControl<Filter>
					ariaLabel="Alert filter"
					value={filter}
					onChange={(key) => {
						setFilter(key);
						setLimit(PAGE_SIZE);
						if (workspaceId) {
							const cached = readCache<AlertInboxItem[]>(
								alertCacheKey(workspaceId, key, PAGE_SIZE),
							);
							if (cached) {
								setAlertsSync(filterAlertsForTab(cached.data, key));
							} else {
								setAlertsSync([]);
							}
						}
					}}
					options={[
						{
							value: "all",
							label: `Signal${summary ? ` · ${signalCount}` : ""}`,
						},
						{
							value: "unread",
							label: `Unread${summary ? ` · ${summary.unread}` : ""}`,
						},
						{
							value: "noise",
							label: `Noise${summary ? ` · ${summary.noise}` : ""}`,
						},
					]}
				/>
			</div>

			{/* Search & Secondary Filters */}
			<div className="mb-6 flex flex-wrap items-center gap-2">
				<Input
					type="search"
					value={query}
					onChange={(e) => setQuery(e.target.value)}
					placeholder="Search alerts"
					aria-label="Search alerts"
					className="h-9 w-full max-w-xs"
				/>
				<div className="w-full sm:w-60 sm:shrink-0">
					<Select
						value={monitorFilter}
						onChange={(e) => setMonitorFilter(e.target.value)}
						aria-label="Filter by monitor"
						className="h-9 w-full"
					>
						<option value="all">All monitors ({monitors.length || monitorOptions.length})</option>
						{monitorOptions.map((m) => (
							<option key={m.id} value={m.id}>
								{m.name} {m.count > 0 ? `(${m.count})` : `(0 alerts)`}
							</option>
						))}
					</Select>
				</div>
				<div className="w-full sm:w-44 sm:shrink-0">
					<Select
						value={impactFilter}
						onChange={(e) => setImpactFilter(e.target.value as ImpactFilter)}
						aria-label="Filter by impact"
						className="h-9 w-full"
					>
						<option value="all">All impacts</option>
						<option value="high">High impact</option>
						<option value="medium">Medium impact</option>
						<option value="low">Low impact</option>
					</Select>
				</div>
				<Input
					type="date"
					value={dateFrom}
					onChange={(e) => setDateFrom(e.target.value)}
					aria-label="From date"
					className="h-9 w-auto"
				/>
				<Input
					type="date"
					value={dateTo}
					onChange={(e) => setDateTo(e.target.value)}
					aria-label="To date"
					className="h-9 w-auto"
				/>
				{(query || monitorFilter !== "all" || impactFilter !== "all" || dateFrom || dateTo) && (
					<Button
						type="button"
						variant="ghost"
						size="sm"
						onClick={() => {
							setQuery("");
							setMonitorFilter("all");
							setImpactFilter("all");
							setDateFrom("");
							setDateTo("");
						}}
					>
						Clear
					</Button>
				)}
				<div className="ml-auto flex items-center gap-2 text-xs text-[var(--ink-subtle)]">
					{lastUpdated ? (
						<span title={lastUpdated.toLocaleString()}>
							Updated {relativeTime(lastUpdated.toISOString())}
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
				</div>
			</div>

			{/* Alerts Feed */}
			{alerts.length === 0 ? (
				filter === "unread" && summary && summary.total > summary.noise ? (
					<EmptyState
						title="All caught up"
						body="You have no unread alerts. Switch to Signal to review past changes."
					/>
				) : (
					<EmptyState
						title="No alerts yet"
						body={
							monitors.length > 0
								? `You have ${monitors.length} active monitor${monitors.length === 1 ? "" : "s"} running. The first check captures the baseline without an alert. When a content change is detected on a future check, an AI summary and alert will appear here.`
								: "When a monitor detects a content change, AI will summarize it here."
						}
						action={
							monitors.length > 0 ? (
								<div className="flex flex-wrap items-center justify-center gap-2">
									<Link href="/monitors" className={buttonClass()}>
										View monitors ({monitors.length})
									</Link>
									<Link href="/monitors/new" className={buttonClass({ variant: "secondary" })}>
										Create another monitor
									</Link>
								</div>
							) : (
								<Link href="/monitors/new" className={buttonClass()}>
									Create a monitor
								</Link>
							)
						}
					/>
				)
			) : visibleAlerts.length === 0 ? (
				monitorFilter !== "all" ? (() => {
					const selMon = monitors.find((m) => m.id === monitorFilter);
					return (
						<EmptyState
							title={`No alerts for ${selMon ? `"${selMon.name}"` : "this monitor"}`}
							body={
								filter === "noise"
									? "No noise held for this monitor. Switch to Signal to check for high-signal alerts."
									: filter === "unread"
										? "No unread alerts for this monitor. Switch to Signal to review past alerts."
										: "This monitor has not detected any content changes yet. The initial check captured the baseline; alerts appear here automatically as soon as a change is detected."
							}
							action={
								<div className="flex flex-wrap items-center justify-center gap-2">
									<Link href={`/monitors/${monitorFilter}`} className={buttonClass()}>
										View monitor details
									</Link>
									<Button
										type="button"
										variant="secondary"
										onClick={() => {
											setMonitorFilter("all");
										}}
									>
										Show all monitors
									</Button>
								</div>
							}
						/>
					);
				})() : (
					<EmptyState
						title="No matching alerts"
						body="No alerts match your current search or filters. Try clearing them."
						action={
							<Button
								type="button"
								variant="secondary"
								onClick={() => {
									setQuery("");
									setMonitorFilter("all");
									setImpactFilter("all");
									setDateFrom("");
									setDateTo("");
								}}
							>
								Clear filters
							</Button>
						}
					/>
				)
			) : (
				<div className="space-y-3">
					{visibleAlerts.map((a) => {
						const parts = parseSummaryParts(a.ai_summary);
						const reason = a.is_noise ? parts.reason : null;
						const headline = reason ?? composeHeadline(parts, a.title);
						const isExpanded = Boolean(expandedDiffs[a.id]);
						const isLoadingDiff = Boolean(loadingDiffs[a.id]);
						const diffDetail = expandedDiffs[a.id];

						return (
							<Card
								key={a.id}
								style={{ contentVisibility: "auto", containIntrinsicSize: "0 120px" }}
								className={`transition-colors ${
									a.is_read
										? "!p-0 border border-[var(--hairline)]"
										: "!p-0 border border-[var(--hairline-strong)] bg-[var(--surface-2)]/40"
								}`}
							>
								{/* Alert Header Row */}
								<div className="flex flex-wrap items-start justify-between gap-3 p-4">
									<div className="flex items-start gap-3 min-w-0 flex-1">
										{/* Brand / Favicon Logo */}
										<BrandLogo
											brand={a.monitor_brand ?? null}
											name={a.monitor_name}
											domain={a.monitor_url}
											size={32}
											className="mt-0.5"
										/>

										<div className="min-w-0 flex-1">
											{/* Top Badges & Monitor Name */}
											<div className="mb-1.5 flex flex-wrap items-center gap-2">
												{!a.is_read ? <Badge tone="info">unread</Badge> : null}
												{a.is_noise ? (
													<Badge tone="warn">noise</Badge>
												) : (
													<CategoryBadge category={a.change_category} />
												)}
												{a.is_noise ? null : (
													<ImpactBadge impact={a.impact ?? parseImpact(a.ai_summary)} />
												)}
												<Link
													href={`/monitors/${a.monitor_id}`}
													className="text-sm font-semibold text-[var(--fg)] hover:text-[var(--primary)] truncate"
												>
													{a.monitor_name}
												</Link>
												<span className="text-xs text-[var(--ink-tertiary)]">·</span>
												<span className="text-xs text-[var(--ink-subtle)]">
													{relativeTime(a.created_at)}
												</span>
											</div>

											{/* AI Summary / Headline */}
											<p
												className="text-[15px] font-medium leading-snug text-[var(--fg)] line-clamp-3"
												title={reason ?? headline}
											>
												{reason ?? headline}
											</p>
											{reason ? (
												<p className="mt-1 text-sm leading-relaxed text-[var(--ink-subtle)] line-through decoration-[var(--hairline-strong)]">
													{parts.detail || a.diff_summary || "Content changed"}
												</p>
											) : null}

											{/* Monitor URL subtitle */}
											<p className="mt-1.5 truncate text-xs text-[var(--ink-subtle)]">
												{a.monitor_url}
											</p>
										</div>
									</div>

									{/* Action Buttons */}
									<div className="flex shrink-0 items-center gap-1.5 self-start pt-1">
										{/* Toggle Diff Preview Button */}
										<Button
											type="button"
											size="sm"
											variant={isExpanded ? "secondary" : "primary"}
											disabled={busy || isLoadingDiff}
											onClick={() => toggleInlineDiff(a)}
											className="text-xs font-medium"
										>
											{isLoadingDiff
												? "Loading…"
												: isExpanded
												? "Hide diff"
												: "Show changes"}
										</Button>

										{/* Mark Read/Unread */}
										<Button
											type="button"
											size="sm"
											variant="ghost"
											disabled={busy}
											onClick={() => markRead(a, !a.is_read)}
											title={a.is_read ? "Mark unread" : "Mark read"}
											className="text-xs"
										>
											{a.is_read ? "Unread" : "Read"}
										</Button>

										{/* Noise Toggle */}
										<Button
											type="button"
											size="sm"
											variant="ghost"
											disabled={busy}
											onClick={() => toggleNoise(a)}
											title={a.is_noise ? "Restore to signal" : "Mark as noise"}
											className="text-xs text-[var(--ink-subtle)] hover:text-[var(--ink)]"
										>
											{a.is_noise ? "Signal" : "Noise"}
										</Button>

										{/* Direct link to detail page */}
										<Link
											href={`/changes/${a.id}`}
											className={buttonClass({ size: "sm", variant: "ghost", className: "text-xs" })}
										>
											Full page ↗
										</Link>
									</div>
								</div>

								{/* Inline Diff Accordion View */}
								{isExpanded && diffDetail ? (
									<div className="border-t border-[var(--hairline)] bg-[var(--surface-2)] p-4">
										{diffDetail.mode === "visual" ? (
											<div className="space-y-3">
												<VisualDiff
													before={
														diffDetail.previous_run_id
															? screenshotUrl(
																	`screenshots/${a.monitor_id}/${diffDetail.previous_run_id}.png`,
																	diffDetail.previous_screenshot_url,
																)
															: diffDetail.previous_screenshot_url
																? screenshotUrl(null, diffDetail.previous_screenshot_url)
																: null
													}
													after={
														diffDetail.run_id
															? screenshotUrl(
																	`screenshots/${a.monitor_id}/${diffDetail.run_id}.png`,
																	diffDetail.screenshot_url,
																)
															: diffDetail.screenshot_url
																? screenshotUrl(null, diffDetail.screenshot_url)
																: null
													}
													diffOverlay={
														diffDetail.diff_screenshot_url
															? diffDetail.run_id
																? screenshotUrl(
																		`screenshots/${a.monitor_id}/${diffDetail.run_id}.diff.png`,
																		diffDetail.diff_screenshot_url,
																	)
																: screenshotUrl(null, diffDetail.diff_screenshot_url)
															: null
													}
												/>
												{diffDetail.diff ? (
													<details className="rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-1)] p-3 text-xs">
														<summary className="cursor-pointer font-medium text-[var(--ink-subtle)] hover:text-[var(--fg)]">
															Perceptual hash details
														</summary>
														<pre className="mt-2 font-mono text-[11px] text-[var(--ink)] whitespace-pre-wrap">
															{diffDetail.diff}
														</pre>
													</details>
												) : null}
											</div>
										) : (
											<GithubDiff
												before={diffDetail.previous_text}
												after={diffDetail.new_text}
												unifiedDiff={diffDetail.diff}
												baseUrl={a.monitor_url}
												stripBullets={LIST_DIFF_MODES.includes(
													diffDetail.mode as MonitorMode,
												)}
											/>
										)}
									</div>
								) : null}
							</Card>
						);
					})}

					{/* Pagination / Load more — based on the unfiltered tab total */}
					{showLoadMore ? (
						<div className="flex flex-col items-center gap-1.5 pt-4">
							<Button
								type="button"
								variant="secondary"
								disabled={loading || busy}
								onClick={() => setLimit((l) => nextAlertLimit(l, tabTotal))}
							>
								Load more
							</Button>
							<p className="text-xs text-[var(--ink-subtle)]">
								Showing the first {alerts.length} alerts for this filter of {tabTotal} total.
							</p>
						</div>
					) : null}
				</div>
			)}
		</div>
	);
}
