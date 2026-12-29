"use client";

import Link from "next/link";
import { useCallback, useEffect, useState, type KeyboardEvent } from "react";
import {
	Badge,
	Button,
	buttonClass,
	EmptyState,
	ErrorBox,
	Input,
	PageHeader,
	Select,
	Spinner,
} from "@/components/ui";
import { api, type ExportFormat } from "@/lib/api";
import { exportFileName, triggerBlobDownload } from "@/lib/download";
import { relativeTime } from "@/lib/format";
import type { Monitor, MonitorRunLog, RunLogPage } from "@/lib/types";
import { usePageTitle } from "@/lib/use-page-title";
import { useAutoRefresh } from "@/lib/use-auto-refresh";
import { ensureWorkspace } from "@/lib/workspace";
import { fetchCached, readCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";

type Outcome = "all" | "success" | "failed" | "changed";

const PAGE_SIZE = 50;

/** Per-run status badge, mirroring the monitor detail run-history table. */
function statusTone(status: string): "neutral" | "success" | "danger" | "info" {
	if (status === "succeeded") return "success";
	if (status === "failed") return "danger";
	if (status === "running") return "info";
	return "neutral";
}

export default function LogsPage() {
	usePageTitle("Logs");
	const initialWs = readCache<string>("activeWorkspaceId")?.data ?? null;
	const initialMonitors = initialWs
		? readCache<Monitor[]>(cacheKeys.monitors(initialWs))?.data
		: undefined;
	const initialLogs = initialWs
		? readCache<RunLogPage>(
				cacheKeys.runLogs(initialWs, {
					monitorId: "all",
					outcome: "all",
					from: "",
					to: "",
					limit: PAGE_SIZE,
				}),
			)?.data
		: undefined;

	const [workspaceId, setWorkspaceId] = useState<string | null>(initialWs);
	const [monitors, setMonitors] = useState<Monitor[]>(initialMonitors ?? []);
	const [rows, setRows] = useState<MonitorRunLog[]>(initialLogs?.items ?? []);
	const [total, setTotal] = useState(initialLogs?.total ?? 0);
	const [outcome, setOutcome] = useState<Outcome>("all");
	const [monitorFilter, setMonitorFilter] = useState<string>("all");
	const [dateFrom, setDateFrom] = useState("");
	const [dateTo, setDateTo] = useState("");
	const [limit, setLimit] = useState(PAGE_SIZE);
	const [urlHydrated, setUrlHydrated] = useState(false);

	useEffect(() => {
		const params = new URLSearchParams(window.location.search);
		const rawOutcome = params.get("outcome");
		const rawLimit = params.get("limit")?.trim() ?? "";
		const parsedLimit = /^-?\d+$/.test(rawLimit) ? Number.parseInt(rawLimit, 10) : NaN;
		queueMicrotask(() => {
			if (
				rawOutcome === "success" ||
				rawOutcome === "failed" ||
				rawOutcome === "changed" ||
				rawOutcome === "all"
			) {
				setOutcome(rawOutcome);
			}
			const mon = params.get("monitor");
			if (mon) setMonitorFilter(mon);
			const from = params.get("from");
			if (from) setDateFrom(from);
			const to = params.get("to");
			if (to) setDateTo(to);
			if (Number.isFinite(parsedLimit)) {
				setLimit(Math.min(200, Math.max(1, parsedLimit)));
			}
			setUrlHydrated(true);
		});
	}, []);

	useEffect(() => {
		if (!urlHydrated || typeof window === "undefined") return;
		const params = new URLSearchParams();
		if (outcome !== "all") params.set("outcome", outcome);
		if (monitorFilter !== "all") params.set("monitor", monitorFilter);
		if (dateFrom) params.set("from", dateFrom);
		if (dateTo) params.set("to", dateTo);
		if (limit !== PAGE_SIZE) params.set("limit", String(limit));
		const qs = params.toString();
		window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`);
	}, [urlHydrated, outcome, monitorFilter, dateFrom, dateTo, limit]);
	const [loading, setLoading] = useState(!initialLogs);
	const [fetching, setFetching] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [refreshTick, setRefreshTick] = useState(0);
	const [exporting, setExporting] = useState<ExportFormat | null>(null);

	const load = useCallback(
		async (ws: string, lim: number, force = false): Promise<RunLogPage> => {
			const key = cacheKeys.runLogs(ws, {
				monitorId: monitorFilter,
				outcome,
				from: dateFrom,
				to: dateTo,
				limit: lim,
			});
			return fetchCached(
				key,
				() =>
					api.listRunLogs(ws, {
						...(monitorFilter !== "all" ? { monitorId: monitorFilter } : {}),
						...(outcome !== "all" ? { outcome } : {}),
						...(dateFrom ? { from: dateFrom } : {}),
						...(dateTo ? { to: dateTo } : {}),
						limit: lim,
					}),
				{ force, maxAgeMs: force ? 0 : 4_000 },
			);
		},
		[monitorFilter, outcome, dateFrom, dateTo],
	);

	useEffect(() => {
		let cancelled = false;
		const force = refreshTick > 0;
		(async () => {
			try {
				const ws = await ensureWorkspace();
				if (cancelled) return;
				setWorkspaceId(ws);
				const page = await load(ws, limit, force);
				if (cancelled) return;
				setRows(page.items);
				setTotal(page.total);
				setError(null);
			} catch (e) {
				if (!cancelled)
					setError(e instanceof Error ? e.message : "Failed to load run logs");
			} finally {
				if (!cancelled) {
					setLoading(false);
					setFetching(false);
				}
			}
		})();
		return () => {
			cancelled = true;
		};
	}, [limit, load, refreshTick]);

	// Load the monitor dropdown once per workspace. Done separately from the
	// run-log fetch so the filter options never jitter as runs refresh.
	useEffect(() => {
		let cancelled = false;
		(async () => {
			try {
				const ws = await ensureWorkspace();
				const list = await fetchCached(
					cacheKeys.monitors(ws),
					() => api.listMonitors(ws),
					{ maxAgeMs: 10_000 },
				);
				if (!cancelled) setMonitors(list);
			} catch {
				// Non-fatal: the dropdown stays empty, list still shows monitor names.
			}
		})();
		return () => {
			cancelled = true;
		};
	}, []);

	// 15s cadence so runs started elsewhere (scheduler, another tab, Run now
	// on a monitor) surface without a manual refresh.
	useAutoRefresh(() => setRefreshTick((n) => n + 1));

	function resetFilters() {
		setMonitorFilter("all");
		setOutcome("all");
		setDateFrom("");
		setDateTo("");
		setLimit(PAGE_SIZE);
	}

	const hasFilters =
		monitorFilter !== "all" || outcome !== "all" || Boolean(dateFrom || dateTo);
	const serverFilters = {
		...(monitorFilter !== "all" ? { monitorId: monitorFilter } : {}),
		...(outcome !== "all" ? { outcome } : {}),
		...(dateFrom ? { from: dateFrom } : {}),
		...(dateTo ? { to: dateTo } : {}),
	};

	async function exportRuns(format: ExportFormat) {
		if (!workspaceId || exporting) return;
		setExporting(format);
		setError(null);
		try {
			const blob = await api.exportRunLogs(workspaceId, serverFilters, format);
			triggerBlobDownload(blob, exportFileName("monitor-runs", format));
		} catch (e) {
			setError(e instanceof Error ? e.message : "Failed to export run logs");
		} finally {
			setExporting(null);
		}
	}

	if (loading) return <Spinner />;

	return (
		<div>
			<PageHeader
				title="Logs"
				description="Every check run across the workspace — successes, failures and detections. Same filters drive the CSV export."
				actions={
					<div className="flex items-center gap-2">
						<Button
							type="button"
							variant="secondary"
							disabled={!workspaceId || exporting !== null}
							onClick={() => exportRuns("csv")}
						>
							{exporting === "csv" ? "Exporting…" : "Export CSV"}
						</Button>
						<Button
							type="button"
							variant="secondary"
							disabled={!workspaceId || exporting !== null}
							onClick={() => exportRuns("json")}
						>
							{exporting === "json" ? "Exporting…" : "Export JSON"}
						</Button>
					</div>
				}
			/>
			{error ? <ErrorBox message={error} /> : null}

			{/* Outcome tabs + filters */}
			<div className="mb-6">
				<OutcomeTabs
					value={outcome}
					total={total}
					onChange={(key) => {
						setOutcome(key);
						setLimit(PAGE_SIZE);
						if (workspaceId) {
							const cached = readCache<RunLogPage>(
								cacheKeys.runLogs(workspaceId, {
									monitorId: monitorFilter,
									outcome: key,
									from: dateFrom,
									to: dateTo,
									limit: PAGE_SIZE,
								}),
							);
							if (cached) {
								setRows(cached.data.items);
								setTotal(cached.data.total);
							} else {
								setRows([]);
								setTotal(0);
								setFetching(true);
							}
						}
					}}
				/>
			</div>

			<div className="mb-6 flex flex-wrap items-center gap-2">
				<div className="w-full sm:w-60 sm:shrink-0">
					<Select
						value={monitorFilter}
						onChange={(e) => {
							setMonitorFilter(e.target.value);
							setLimit(PAGE_SIZE);
						}}
						aria-label="Filter by monitor"
						className="h-9 w-full"
					>
						<option value="all">All monitors</option>
						{monitors.map((m) => (
							<option key={m.id} value={m.id}>
								{m.name}
							</option>
						))}
					</Select>
				</div>
				<Input
					type="date"
					value={dateFrom}
					onChange={(e) => {
						setDateFrom(e.target.value);
						setLimit(PAGE_SIZE);
					}}
					aria-label="From date"
					className="h-9 w-auto"
				/>
				<Input
					type="date"
					value={dateTo}
					onChange={(e) => {
						setDateTo(e.target.value);
						setLimit(PAGE_SIZE);
					}}
					aria-label="To date"
					className="h-9 w-auto"
				/>
				{hasFilters ? (
					<Button type="button" variant="ghost" size="sm" onClick={resetFilters}>
						Clear
					</Button>
				) : null}
			</div>

			{/* Results are the tabpanel controlled by the outcome tablist above. */}
			<div
				id="run-results"
				role="tabpanel"
				aria-labelledby={`outcome-tab-${outcome}`}
				tabIndex={0}
			>
			{/* Run table */}
			{fetching && rows.length === 0 ? (
				<div className="flex justify-center py-12">
					<Spinner />
				</div>
			) : rows.length === 0 ? (
				error ? null : hasFilters ? (
					<EmptyState
						title="No matching runs"
						body="No runs match your current filters. Try clearing them."
						action={
							<Button type="button" variant="secondary" onClick={resetFilters}>
								Clear filters
							</Button>
						}
					/>
				) : (
					<EmptyState
						title="No runs yet"
						body="Runs appear here the moment a check is queued — manual or scheduled."
						action={
							<Link href="/monitors/new" className={buttonClass()}>
								Create a monitor
							</Link>
						}
					/>
				)
			) : (
				<div className={`surface mb-4 overflow-hidden transition-opacity ${fetching ? "opacity-60" : ""}`}>
					<div className="overflow-x-auto">
						<table className="w-full text-left text-sm">
							<thead>
								<tr className="border-b border-[var(--hairline)] bg-[var(--surface-1)]">
									{["Monitor", "Status", "Changed", "HTTP", "Latency", "Error", "Finished"].map(
										(h) => (
											<th
												key={h}
												className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--ink-subtle)]"
											>
												{h}
											</th>
										),
									)}
								</tr>
							</thead>
							<tbody className="divide-y divide-[var(--border)]">
								{rows.map((r) => (
									<tr
										key={r.id}
										style={{ contentVisibility: "auto", containIntrinsicSize: "0 48px" }}
										className="transition hover:bg-[var(--surface-2)]"
									>
										<td className="max-w-xs px-4 py-3">
											<Link
												href={`/logs/${r.id}`}
												className="block truncate font-medium text-[var(--fg)] hover:text-[var(--primary)]"
												title="Open run detail"
											>
												{r.monitor_name}
											</Link>
										</td>
										<td className="px-4 py-3">
											<Badge tone={statusTone(r.status)}>{r.status}</Badge>
										</td>
										<td className="px-4 py-3">
											{r.changed && r.change_id ? (
												<Link href={`/changes/${r.change_id}`}>
													<Badge tone="warn">view diff</Badge>
												</Link>
											) : r.status === "succeeded" ? (
												<span
													className="text-[var(--ink-tertiary)]"
													title="Baseline or unchanged content"
												>
													—
												</span>
											) : (
												<span className="text-[var(--ink-tertiary)]">—</span>
											)}
										</td>
										<td className="px-4 py-3 tabular-nums text-[var(--ink-muted)]">
											{r.http_status ?? "—"}
										</td>
										<td className="px-4 py-3 tabular-nums text-[var(--ink-muted)]">
											{r.latency_ms != null ? `${r.latency_ms}ms` : "—"}
										</td>
										<td
											className="max-w-[14rem] truncate px-4 py-3 text-[var(--ink-muted)]"
											title={
												r.error_message
													? `${r.error_code ?? "error"} — ${r.error_message}`
													: undefined
											}
										>
											{r.error_code ?? "—"}
										</td>
										<td className="px-4 py-3 text-[var(--ink-subtle)]">
											<span
												title={new Date(
													r.finished_at ?? r.scheduled_at,
												).toLocaleString()}
											>
												{relativeTime(r.finished_at ?? r.scheduled_at)}
											</span>
										</td>
									</tr>
								))}
							</tbody>
						</table>
					</div>
				</div>
			)}

			{/* Pagination / Load more */}
			{rows.length < total ? (
				<p className="mb-4 text-center text-xs text-[var(--ink-subtle)]">
					Showing {rows.length} of {total} runs for this filter.
				</p>
			) : null}
			{rows.length >= limit && rows.length < total ? (
				<div className="flex justify-center">
					<Button
						type="button"
						variant="secondary"
						onClick={() => setLimit((l) => l + PAGE_SIZE)}
					>
						Load more
					</Button>
				</div>
			) : null}
			</div>
		</div>
	);
}

function OutcomeTabs({
	value,
	total,
	onChange,
}: {
	value: Outcome;
	total: number;
	onChange: (key: Outcome) => void;
}) {
	const labels: Record<Outcome, string> = {
		all: "All" + (value === "all" && total > 0 ? ` · ${total}` : ""),
		success: "Success",
		failed: "Failed",
		changed: "Changed",
	};
	const keys = Object.keys(labels) as Outcome[];

	function onKeyDown(e: KeyboardEvent<HTMLButtonElement>, key: Outcome) {
		const idx = keys.indexOf(key);
		let next: Outcome | null = null;
		if (e.key === "ArrowRight") next = keys[(idx + 1) % keys.length];
		else if (e.key === "ArrowLeft") next = keys[(idx - 1 + keys.length) % keys.length];
		else if (e.key === "Home") next = keys[0];
		else if (e.key === "End") next = keys[keys.length - 1];
		if (next === null) return;
		e.preventDefault();
		onChange(next);
		document.getElementById(`outcome-tab-${next}`)?.focus();
	}

	return (
		<div className="flex flex-wrap gap-2" role="tablist" aria-label="Run outcome filter">
			{keys.map((key) => (
				<button
					key={key}
					id={`outcome-tab-${key}`}
					type="button"
					role="tab"
					aria-selected={value === key}
					aria-controls="run-results"
					tabIndex={value === key ? 0 : -1}
					onKeyDown={(e) => onKeyDown(e, key)}
					onClick={() => onChange(key)}
					className={`rounded-[8px] border px-3 py-1.5 text-sm font-medium transition ${
						value === key
							? "border-transparent bg-[var(--primary)] text-white"
							: "border-[var(--hairline)] bg-[var(--surface-1)] text-[var(--muted)] hover:border-[var(--hairline-strong)] hover:text-[var(--fg)]"
					}`}
				>
					{labels[key]}
				</button>
			))}
		</div>
	);
}
